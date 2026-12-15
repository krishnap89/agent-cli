# agent-cli

A minimal coding agent for your terminal that works with a local
OpenAI-compatible server (vLLM, llama.cpp, Ollama, LM Studio...) running Qwen.
It talks to the server over plain HTTP (stdlib urllib, no openai SDK) and
does NOT need native tool/function calling: tools are described in the
system prompt and the agent parses `<tool_call>` blocks from plain text.

## Setup
    pip install -e .
    export AGENT_BASE_URL=http://localhost:8000/v1
    export AGENT_MODEL=Qwen2.5-Coder-32B-Instruct   # name your server reports at /v1/models
    export AGENT_API_KEY=not-needed                 # set if your server requires one

Or put them in `.env` in the project, or in `~/.config/agent-cli/.env` for every
project. See [Configuration](docs/configuration.md) for all settings.

## Use
    agent --version                         # show the version (also on coder, agent-ui, agent-playground)
    agent --check                           # test server, list model names
    agent                                   # interactive REPL
    agent "add type hints to utils.py"
    agent --chat                            # chat only: no tools, no file access
    agent -c "explain Python decorators"
    agent -u http://gpu-box:8000/v1 -m qwen -y "run the tests and fix failures"
    agent -m nemotron --format action       # model that needs ACTION lines instead of <tool_call>
    agent --format native                   # OpenAI-style function calling (tools / role "tool")

In the REPL: /chat and /agent switch modes, /cd switches folder (see
[Switching folders](docs/folders.md)), `/model <name> [xml|action|native]` switches model and
tool-call format together (see [Tool calling](docs/tool-calling.md)), /clear resets, /exit quits.
`agent` does not index the folder when it starts; run /map when you want the repo map.
Multi-line: pasted text is kept together (press Enter on an empty line to send),
or type """ on its own line to start and end a multi-line message.

Each turn ends with how long it took and its tokens
(`done in 6.2s, 3 tool calls · ↑ 12.3k (9.1k cached) ↓ 840 · 38 tok/s`).

Two more commands share the same server settings:

    coder src/billing/tax.py                # Aider-style: you pick the files, it edits them
    agent-ui                                # coder in the browser

## Docs

| Topic | |
|---|---|
| [Configuration](docs/configuration.md) | every `AGENT_*` setting, `.env` files |
| [Tool calling](docs/tool-calling.md) | how calls are read without server support, the action format, approvals, cut-off replies |
| [coder](docs/coder.md) | the Aider-style assistant: /add, /read, SEARCH/REPLACE edits, /undo |
| [Switching folders](docs/folders.md) | `/cd` and per-folder sessions |
| [Change style](docs/style.md) | smallest-change rules, risk note, `shortcut:` markers and /debt |
| [Automatic checks](docs/checks.md) | lint and tests after edits, with automatic fixes |
| [Micro-agent loop](docs/micro.md) | `/micro`: an edit loop of small roles, optionally one model per role |
| [Kotlin / Android](docs/android.md) | Gradle compile checks, ktlint, the corporate proxy |
| [Jira](docs/jira.md) | read-only Jira tools and `/jira-plan` |
| [Masking secrets and personal data](docs/redaction.md) | what is masked before anything reaches the server |
| [Project notes and skills](docs/notes-and-skills.md) | project notes file, project and global skills |
| [Code review](docs/review.md) | `/review` of changes, branches and commit ranges |
| [Test generation](docs/test-gen.md) | `/test-gen` |
| [KDoc / Javadoc generation](docs/doc-gen.md) | `/doc` |
| [Web UI and playground](docs/web-ui.md) | `agent-ui` and `agent-playground` |
| [Editors (ACP)](docs/acp.md) | `agent-acp`: coder in Zed, JetBrains IDEs and Android Studio |
| [Repo map and code graph](docs/repo-map-and-graph.md) | `/map`, `agent graph` for Kotlin, Swift and TS/JS |

## Extending
Add a schema to TOOL_SCHEMAS in tools.py and a matching `t_<name>` method
(and its kind in TOOL_KINDS).

Everything `agent` and `coder` show or ask goes through `agent_cli/ui.py`: `Coder`,
`Agent` and `Tools` take a `ui` (default `TerminalUI`, the Rich terminal). To drive
them from another front end, implement `UI`: `say`, `status`, `confirm`, `stream`,
`thought`, `tool_start` / `tool_done` and `plan`.

## Credits
The change-style rules, risk note, `shortcut:` markers, the "what could be deleted"
review item and `agent graph audit` adapt ideas from
[ponytail](https://github.com/DietrichGebert/ponytail) by Dietrich Gebert (MIT
license). The rules text here is a rewrite, not a copy.
