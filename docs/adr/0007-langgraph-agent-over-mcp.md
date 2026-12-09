# The answering agent is a LangGraph loop over our own MCP server

When someone asks through Claude Desktop or Claude Code, their assistant is the agent and our
MCP server only provides tools. To answer people who have no such assistant (a web page, an API,
a chat bot), and to measure answer quality, we run an agent of our own: `czech-data-agent ask`.

- **The tools come from the MCP server**, over stdio locally or over HTTP from the public server,
  so the agent and every external client use exactly the same tools. We do not reimplement them.
- **LangGraph** gives an explicit graph (agent ⇄ tools, then a forced wrap-up at the step limit),
  a checkpointer for follow-up questions in one conversation, and streamed steps for the UI.
  Tool failures, such as a wrong column name in SQL, go back to the model as error messages so it
  can fix them, instead of ending the run.
- **Claude Opus 5.5** with adaptive thinking at `medium` effort. Each question costs a few
  model turns; the evaluation prints the tokens so cheaper models can be compared on the same
  questions.
- We wrap MCP tools as LangChain tools ourselves (`mcp_tools`, ~30 lines):
  `langchain-mcp-adapters` does not work with MCP SDK 2 yet.
- **Answers are evaluated, not only searches**: `eval/answer_questions.json` holds questions whose
  numbers were computed beforehand from the data. Grading checks for those numbers and for the
  right dataset among the tool calls, deterministically, with no LLM judge to pay for or to trust.

## Considered options

- **The prebuilt ReAct agent** (`create_agent`): less code, but no wrap-up step at the limit, and
  the graph is hidden, while showing it is part of the point of this project.
- **No agent, MCP only**: enough for people with an MCP-capable assistant; it cannot be measured or
  offered to anyone else.
