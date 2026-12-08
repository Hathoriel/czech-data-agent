"""The agent loop with a scripted model: no API key, no cost, deterministic."""

from typing import Any

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import ToolException, tool

from czech_data_agent import agent as agent_module
from czech_data_agent.agent import Agent, build_graph


class ScriptedModel(BaseChatModel):
    """Replies with the next scripted message; records what it was shown."""

    script: list[AIMessage]
    seen: list[list[BaseMessage]] = []

    @property
    def _llm_type(self) -> str:
        return "scripted"

    def bind_tools(self, tools: Any, **kwargs: Any) -> "ScriptedModel":
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        self.seen.append(list(messages))
        return ChatResult(generations=[ChatGeneration(message=self.script.pop(0))])


def call(name: str, args: dict, id: str) -> AIMessage:
    return AIMessage("", tool_calls=[{"name": name, "args": args, "id": id}])


@tool
def search_datasets(query: str) -> str:
    """Search the catalog."""
    return "Nehody s účastí chodců (Brno) iri=https://data.gov.cz/x"


@tool
def query_data(distribution: str, sql: str) -> str:
    """Run SQL."""
    if "rok" in sql:
        raise ToolException("Binder Error: column rok not found; columns: datum, id")
    return "[[2024, 248]]"


TOOLS = [search_datasets, query_data]


def make_agent(script: list[AIMessage]) -> tuple[Agent, ScriptedModel]:
    from langgraph.checkpoint.memory import InMemorySaver

    model = ScriptedModel(script=script, seen=[])
    return Agent(build_graph(model, TOOLS, checkpointer=InMemorySaver())), model


async def test_agent_searches_queries_recovers_from_sql_error_and_answers():
    agent, model = make_agent(
        [
            call("search_datasets", {"query": "nehody chodců Brno"}, "c1"),
            call("query_data", {"distribution": "d", "sql": "SELECT rok"}, "c2"),
            call("query_data", {"distribution": "d", "sql": "SELECT year(datum)"}, "c3"),
            AIMessage("V roce 2024 248 nehod. Zdroj: https://data.gov.cz/x"),
        ]
    )
    answer = await agent.ask("Kolik bylo nehod chodců v Brně?")

    assert answer.text.startswith("V roce 2024 248")
    assert [c.name for c in answer.tool_calls] == ["search_datasets", "query_data", "query_data"]
    assert [c.ok for c in answer.tool_calls] == [True, False, True]
    # The SQL error reached the model, which is how it could fix the query.
    assert "column rok not found" in str(model.seen[2][-1].content)
    assert answer.steps == 4


async def test_step_limit_forces_an_answer_without_tools(monkeypatch):
    monkeypatch.setattr(agent_module, "MAX_STEPS", 2)
    agent, model = make_agent(
        [
            call("search_datasets", {"query": "a"}, "c1"),
            call("search_datasets", {"query": "b"}, "c2"),
            AIMessage("Nenašel jsem data, která by odpověděla."),
        ]
    )
    answer = await agent.ask("?")
    assert answer.text == "Nenašel jsem data, která by odpověděla."
    assert "used all your steps" in str(model.seen[-1][-1].content)


async def test_follow_up_question_sees_the_earlier_conversation():
    agent, model = make_agent([AIMessage("První odpověď."), AIMessage("Druhá odpověď.")])
    await agent.ask("První otázka", thread="t")
    answer = await agent.ask("A co v Praze?", thread="t")
    assert answer.text == "Druhá odpověď."
    assert answer.tool_calls == []
    shown = [m.content for m in model.seen[-1]]
    assert "První otázka" in shown and "První odpověď." in shown


async def test_mcp_tools_wrap_the_real_server(monkeypatch, service):
    from mcp import Client

    from czech_data_agent import server

    monkeypatch.setattr(server, "service", lambda: service)
    async with Client(server.mcp) as client:
        tools = {t.name: t for t in await agent_module.mcp_tools(client)}
        assert {"search_datasets", "query_data", "get_dataset"} <= set(tools)
        found = await tools["search_datasets"].ainvoke({"query": "nehody chodců"})
        assert "chodc" in found
        missing = await tools["get_dataset"].ainvoke({"id": "nope"})
        assert "Nothing with id nope" in missing  # an error the model can read, not a crash
