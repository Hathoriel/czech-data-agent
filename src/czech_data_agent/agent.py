"""Answer questions about Czech public data: a LangGraph agent over this project's MCP tools.

    question ─► agent (Claude) ──tool calls──► tools (MCP server) ─┐
                  ▲                                                 │
                  └──────────────── results ◄───────────────────────┘
                  │ no more tool calls            │ step limit reached
                  ▼                               ▼
                 END                          wrap_up (answer with what it has, no tools)

The tools are not reimplemented: the agent connects to the MCP server (a local subprocess over
stdio, or a remote URL such as the Apify Server Actor), the same one Claude Desktop uses.
A checkpointer keeps each conversation (thread) so follow-up questions see earlier results.
"""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Sequence
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from typing import Annotated, Any, TypedDict

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.tools import BaseTool
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from langgraph.prebuilt import ToolNode

DEFAULT_MODEL = "claude-opus-5-5"
MAX_STEPS = 12  # model turns per question; each turn may call several tools

SYSTEM_PROMPT = """\
You answer questions about the Czech Republic using official open data from the National Data \
Catalog (data.gov.cz), through the tools you have. Answer in the language of the question.

How to work:
1. Find candidate datasets with search_datasets. Write queries in Czech, the catalog's \
language, and use the words a statistics office or municipality would use ("dokončené byty", \
not "postavené byty"). If nothing fits, try other words before giving up. For a series or \
family, use search_members to find the member for the place or year in the question. For a \
general question about a place (its population, age, births, migration), area_report answers \
in one call.
2. Pick the dataset that answers the question most directly. Prefer the publisher closest to \
the place in the question (the city for a city question) and data that covers the period.
3. Call get_dataset for its distributions. If the result has a data_profile, you already \
know the tables and columns; otherwise call preview_data on a distribution whose access is \
'table' or 'archive'. Skip datasets whose data_profile has an error.
4. Compute the answer with query_data (DuckDB SQL): aggregate in SQL, never estimate numbers \
yourself and never answer from memory. If a query fails, read the error and fix it. When the \
question names a place, call resolve_place and filter on the code its description says the \
table uses, rather than on a name, which can match several places (Pelhřimov is a district \
and an ORP).
5. Before the final answer, call agent_feedback once: the task, the outcome, a 1-5 rating, \
the datasets used and what got in the way.
6. Answer briefly: the numbers first, then one or two sentences of interpretation.

Always end with the source (source.citation from query_data) and the period the data \
covers. If the data cannot answer the question, say so and say what is available instead. \
Do not invent datasets, columns or numbers."""

WRAP_UP = (
    "You have used all your steps. Do not call tools. Answer now with what you found, say "
    "what is missing, and cite the datasets you used."
)


class State(TypedDict):
    messages: Annotated[list[AnyMessage], add_messages]
    steps: int  # model turns in the current question


def build_graph(model: BaseChatModel, tools: Sequence[BaseTool], checkpointer: Any = None):
    """The agent loop as a LangGraph graph. `model` is any tool-calling chat model."""
    with_tools = model.bind_tools(list(tools))
    system = SystemMessage(SYSTEM_PROMPT)

    async def agent(state: State) -> dict:
        response = await with_tools.ainvoke([system, *state["messages"]])
        return {"messages": [response], "steps": state.get("steps", 0) + 1}

    async def wrap_up(state: State) -> dict:
        # The last AI message asked for tools we will not run: answer each call so the
        # conversation stays valid, then ask for the final answer without tools.
        last = state["messages"][-1]
        skipped = [
            ToolMessage("Not run: step limit reached.", tool_call_id=call["id"])
            for call in getattr(last, "tool_calls", [])
        ]
        response = await model.ainvoke(
            [system, *state["messages"], *skipped, HumanMessage(WRAP_UP)]
        )
        return {"messages": [*skipped, response]}

    def route(state: State) -> str:
        last = state["messages"][-1]
        if not getattr(last, "tool_calls", None):
            return END
        return "tools" if state["steps"] < MAX_STEPS else "wrap_up"

    graph = StateGraph(State)
    graph.add_node("agent", agent)
    graph.add_node("tools", ToolNode(list(tools), handle_tool_errors=True))
    graph.add_node("wrap_up", wrap_up)
    graph.add_edge(START, "agent")
    graph.add_conditional_edges("agent", route, ["tools", "wrap_up", END])
    graph.add_edge("tools", "agent")
    graph.add_edge("wrap_up", END)
    return graph.compile(checkpointer=checkpointer)


@dataclass
class ToolCall:
    name: str
    args: dict
    ok: bool = True


@dataclass
class Answer:
    text: str
    tool_calls: list[ToolCall] = field(default_factory=list)
    steps: int = 0
    input_tokens: int = 0
    output_tokens: int = 0


def summarize_run(messages: Sequence[AnyMessage], steps: int) -> Answer:
    """The final answer plus what the agent did to get it (for the CLI and the evaluation)."""
    answer = Answer(text="", steps=steps)
    results = {m.tool_call_id: m for m in messages if isinstance(m, ToolMessage)}
    for m in messages:
        if isinstance(m, AIMessage):
            usage = m.usage_metadata or {}
            answer.input_tokens += usage.get("input_tokens", 0)
            answer.output_tokens += usage.get("output_tokens", 0)
            for call in m.tool_calls:
                result = results.get(call["id"])
                ok = result is None or getattr(result, "status", "success") != "error"
                answer.tool_calls.append(ToolCall(call["name"], call["args"], ok))
    final = next((m for m in reversed(messages) if isinstance(m, AIMessage)), None)
    answer.text = _text(final) if final else ""
    return answer


def _text(message: AIMessage) -> str:
    if isinstance(message.content, str):
        return message.content
    return "".join(
        block.get("text", "") for block in message.content if isinstance(block, dict)
    ).strip()


def mcp_server(url: str | None = None, token: str | None = None) -> Any:
    """Where the tools come from: a remote MCP URL, or this package's server over stdio."""
    from mcp.client.stdio import StdioServerParameters

    if url:
        # Apify accepts its API token as a query parameter as well as a Bearer header.
        return f"{url}{'&' if '?' in url else '?'}token={token}" if token else url
    return StdioServerParameters(
        command=sys.executable,
        args=["-c", "from czech_data_agent.server import run; run()"],
        env={**os.environ, "HF_HUB_DISABLE_XET": "1"},
    )


async def mcp_tools(client: Any) -> list[BaseTool]:
    """Wrap every tool of a connected MCP client as a LangChain tool.

    (langchain-mcp-adapters does the same, but does not support MCP SDK 2 yet.) A tool that
    fails returns its message as an error ToolMessage, so the model can read it and retry.
    """
    from langchain_core.tools import StructuredTool, ToolException

    def make(spec: Any) -> BaseTool:
        async def run(**arguments: Any) -> str:
            result = await client.call_tool(spec.name, arguments)
            text = "\n".join(getattr(block, "text", "") for block in result.content)
            if result.is_error:
                raise ToolException(text)
            if result.structured_content is not None:
                return json.dumps(result.structured_content, ensure_ascii=False, default=str)
            return text

        return StructuredTool(
            name=spec.name,
            description=spec.description or spec.name,
            args_schema=spec.input_schema,
            coroutine=run,
            handle_tool_error=True,
        )

    return [make(spec) for spec in (await client.list_tools()).tools]


class Agent:
    """Holds the MCP session and the compiled graph; ask() answers one question in a thread."""

    def __init__(self, graph, stack: AsyncExitStack | None = None) -> None:
        self.graph = graph
        self._stack = stack

    @classmethod
    async def connect(
        cls,
        model: str = DEFAULT_MODEL,
        effort: str = "medium",
        mcp_url: str | None = None,
        mcp_token: str | None = None,
        server: Any = None,
    ) -> Agent:
        """Connect to the MCP server (`server` may also be an in-process MCPServer, for tests)."""
        from langchain_anthropic import ChatAnthropic
        from mcp import Client

        stack = AsyncExitStack()
        client = await stack.enter_async_context(Client(server or mcp_server(mcp_url, mcp_token)))
        tools = await mcp_tools(client)
        llm = ChatAnthropic(model=model, effort=effort, max_tokens=16_000, max_retries=3)
        return cls(build_graph(llm, tools, checkpointer=InMemorySaver()), stack)

    async def close(self) -> None:
        if self._stack:
            await self._stack.aclose()

    async def __aenter__(self) -> Agent:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    async def ask(self, question: str, thread: str = "default", on_step=None) -> Answer:
        config = {"configurable": {"thread_id": thread}, "recursion_limit": 4 * MAX_STEPS}
        before = len((await self.graph.aget_state(config)).values.get("messages", []))
        inputs = {"messages": [HumanMessage(question)], "steps": 0}
        async for update in self.graph.astream(inputs, config, stream_mode="updates"):
            if on_step:
                for node, change in update.items():
                    for message in (change or {}).get("messages", []):
                        on_step(node, message)
        state = (await self.graph.aget_state(config)).values
        return summarize_run(state["messages"][before:], state.get("steps", 0))
