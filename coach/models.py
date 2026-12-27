"""Language models the coach can use: Claude, or Qwen hosted in Ollama.

Ollama accepts requests in the Anthropic format, so one client library and one
message format serve both. The differences between them are handled here.
"""
from functools import cache

from anthropic import AsyncAnthropic, Timeout

from config import get_config

_CLAUDE_MODEL = "claude-sonnet-4-6"
_MAX_TOKENS = 4096

# Ollama may need minutes to load the model and read a long prompt, but a server
# that is down should be reported quickly
_QWEN_TIMEOUT = Timeout(600, connect=5)


@cache
def _client(model: str) -> AsyncAnthropic:
    if model == "qwen":
        return AsyncAnthropic(
            base_url=get_config().ollama_base_url,
            api_key="ollama",  # required by the client, ignored by Ollama
            timeout=_QWEN_TIMEOUT,
            max_retries=0,
        )
    return AsyncAnthropic()


def _without_cache_control(blocks: list[dict]) -> list[dict]:
    return [{k: v for k, v in b.items() if k != "cache_control"} for b in blocks]


async def create_message(model: str, system: list, tools: list, messages: list):
    """Send one request to the chosen model ("claude" or "qwen")."""
    if model == "qwen":
        return await _client(model).messages.create(
            model=get_config().ollama_model,
            max_tokens=_MAX_TOKENS,
            system=_without_cache_control(system),  # Ollama has no prompt caching markers
            tools=_without_cache_control(tools),
            messages=messages,
            thinking={"type": "disabled"},  # much faster on modest hardware
        )
    return await _client(model).messages.create(
        model=_CLAUDE_MODEL,
        max_tokens=_MAX_TOKENS,
        system=system,
        tools=tools,
        messages=messages,
    )


def content_to_dicts(content: list) -> list[dict]:
    """Convert reply blocks to plain dicts that either model accepts as history.

    Thinking blocks are dropped, because Claude can reject thinking it did not write.
    """
    return [
        block.model_dump()
        for block in content
        if block.type not in ("thinking", "redacted_thinking")
    ]
