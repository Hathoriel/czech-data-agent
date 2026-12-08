"""Czech Data Agent: an AI agent and MCP server over Czech public open data."""


def main() -> None:
    from .cli import main as cli_main

    cli_main()
