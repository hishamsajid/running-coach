import asyncio
import json
import os
import sys
from pathlib import Path

from anthropic import APIError
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from datetime import date

from coach.models import content_to_dicts, create_message
from coach.prompts import build_cached_system
from config import MODEL_NAMES, SOURCE_NAMES

PROJECT_ROOT = Path(__file__).parent.parent


async def run_agent(source: str, model: str):
    cached_system = build_cached_system(source, f"Today's date is {date.today().strftime('%A %Y-%m-%d')}.")
    server_script = str(PROJECT_ROOT / f"{source}_mcp" / "server.py")

    server_params = StdioServerParameters(
        command=sys.executable,
        args=[server_script],
        env=os.environ.copy(),
    )

    async with stdio_client(server_params) as (read, write):
        async with ClientSession(read, write) as mcp_session:
            await mcp_session.initialize()

            tools_result = await mcp_session.list_tools()
            anthropic_tools = [
                {
                    "name": tool.name,
                    "description": tool.description,
                    "input_schema": tool.inputSchema,
                }
                for tool in tools_result.tools
            ]

            messages = []
            event_loop = asyncio.get_event_loop()

            print(f"Running Coach is ready, using {MODEL_NAMES[model]} with {SOURCE_NAMES[source]} data. Ask me anything about your training.")
            print("Type 'quit' to exit.\n")

            while True:
                try:
                    user_input = await event_loop.run_in_executor(
                        None, lambda: input("You: ").strip()
                    )
                except (EOFError, KeyboardInterrupt):
                    print("\nGoodbye! Keep running!")
                    break

                if not user_input:
                    continue
                if user_input.lower() in ("quit", "exit", "q"):
                    print("Goodbye! Keep running!")
                    break

                turn_start = len(messages)
                messages.append({"role": "user", "content": user_input})

                # Inner agentic loop — runs until the model stops calling tools
                while True:
                    try:
                        response = await create_message(
                            model,
                            system=cached_system,
                            tools=anthropic_tools,
                            messages=messages,
                        )
                    except APIError as e:
                        print(f"\n{MODEL_NAMES[model]} couldn't answer: {e}\n")
                        del messages[turn_start:]  # forget the failed turn
                        break

                    if response.stop_reason == "end_turn":
                        text = next(
                            (b.text for b in response.content if b.type == "text"),
                            "",
                        )
                        if text:
                            print(f"\nCoach: {text}\n")
                        messages.append(
                            {"role": "assistant", "content": content_to_dicts(response.content)}
                        )
                        break

                    elif response.stop_reason == "tool_use":
                        messages.append(
                            {"role": "assistant", "content": content_to_dicts(response.content)}
                        )
                        tool_results = []

                        for block in response.content:
                            if block.type == "tool_use":
                                print(f"  [{block.name}...]", flush=True)
                                try:
                                    result = await mcp_session.call_tool(
                                        block.name, block.input
                                    )
                                    content = (
                                        result.content[0].text
                                        if result.content
                                        else "{}"
                                    )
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
                        # Unexpected stop reason — surface it and exit inner loop
                        messages.append(
                            {"role": "assistant", "content": content_to_dicts(response.content)}
                        )
                        break
