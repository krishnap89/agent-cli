# Editors (Agent Client Protocol)

`agent-acp` runs coder inside an editor's AI chat over the
[Agent Client Protocol](https://agentclientprotocol.com), version 1. The editor
starts it and talks JSON-RPC on its stdin and stdout. Your model server and every
`AGENT_*` setting work as in the terminal.

What you get:

- **Three modes**, picked in the editor's chat: **Code** (the default) edits files,
  **Ask** only answers, and **Agent** works through a task with tools, as `agent`
  does in the terminal. See [Agent mode](#agent-mode). If your editor shows no
  mode picker, set `AGENT_ACP_MODE` to `ask`, `code` or `agent` in the config's
  `env` to choose the mode new sessions start in.
- **Streamed answers**, with the model's thinking shown apart, where the editor
  shows thoughts.
- **Each edit is a diff you approve.** Every SEARCH/REPLACE block becomes a tool
  call with a diff. It is written only after you choose *Allow*, and *Reject*
  tells the model the file is unchanged. Edits go through the editor's buffers,
  unsaved changes included, when the editor offers that. Otherwise they go to disk.
- **Files you mention** (`@file`, or dragged into the prompt) are added to the
  chat as editable files. When the model asks for other files, you are asked
  whether to add them.
- **Slash commands**: `/review`, `/test-gen`, `/doc` and `/compile`, with their
  progress shown as tool calls. See [Slash commands](#slash-commands).
- **Stop** cancels the turn, including a pending approval.

## Agent mode

Agent mode runs the same tool loop as `agent` in the terminal, in the session's
folder and with the tool-call format set by `AGENT_TOOL_FORMAT` (`xml`, `action` or
`native`). See [Tool calling](tool-calling.md). Each tool the model runs is shown
as a tool call:

| Tool | Shown as | Example title |
|---|---|---|
| `read_file`, `list_dir`, `outline`, `repo_map`, `dependency_graph` | read | Read LoginViewModel.kt:40-80 |
| `search` | search | Search 'fun login' |
| `run_command` | execute | Run ./gradlew test |
| `write_file`, `edit_file`, `apply_patch` | edit, with a diff | Edit LoginViewModel.kt |
| `jira_issue`, `jira_search` | fetch | Jira PROJ-123 |
| `todo` | the plan, not a tool call | |

Reads and edits carry the file's location, so the editor can jump to the line.
Long output shows its start and end, with the middle left out. The model still
gets up to 8,000 characters, as in the terminal.

**Permissions.** Reads and searches never ask. Every command and every edit asks,
with the diff shown first for edits:

- **Allow** runs it this once.
- **Always allow** stops asking for the rest of the session. For edits it covers
  all edits. For a command it covers the same program, the first word
  (`./gradlew` allows any `./gradlew ...`). A command with shell operators (`;`,
  `&&`, `|`, redirections, `$(...)`) is remembered only as that exact command, so
  allowing `cd app && ./gradlew test` never allows `cd app && rm ...`.
- **Reject** skips it. The model is told the user declined, and goes on.

**Files.** `read_file` and the edit tools read the editor's buffers, unsaved
changes included, and edits are written through the editor, when it offers that.
`search`, `outline` and the repo map read the files on disk. Files you attach to
the prompt are named in it, and the model reads them itself.

**Commands** stream their output into the tool call while they run, and time out
after 120 seconds. **Stop** kills the running command and everything it started,
and ends the turn. The model is told on the next prompt that the turn was
cancelled. A turn that reaches `AGENT_MAX_TURNS` model calls (default 30) stops
with the editor's "max turn requests" reason.

Agent mode has a history of its own: switching between Agent and Code or Ask
keeps each history, but they don't see each other's.

## Slash commands

The editor lists the commands of the current mode when you type `/`. The list
changes when you switch modes.

| Command | Argument | Modes |
|---|---|---|
| `/review` | nothing (uncommitted changes), `staged`, `<branch>`, `A..B`, or files | Ask, Code, Agent |
| `/test-gen` | `<Class> [method]`, or the class's file | Code, Agent |
| `/doc` | a class, file or folder; add `--update` to refresh stale docs | Code, Agent |
| `/compile` | nothing, or `all` | Code, Agent |

A prompt that starts with one of these runs that command. Files you attach to the
prompt are added to its argument, so `/review` with two `@file`s reviews those
files. Any other `/word` goes to the model as ordinary text. A command typed in a
mode that doesn't have it gets a short note instead.

Every yes/no question a command asks is a permission request in the editor. None
of them waits for typed input.

- **`/review`** first shows what it read as a tool call with the files' locations.
  A large diff is reviewed in chunks, one tool call per file or commit, each
  holding that chunk's findings. The merged review streams as the message. The
  review stays in the chat, so the next prompt can be "fix 1 and 3". In Code and
  Ask mode you are asked whether to add the reviewed files to the chat. In Agent
  mode the model reads them itself, so it doesn't ask.
- **`/test-gen`** streams its plan, then asks *Accept plan* or *Cancel*. To change
  the plan, choose *Cancel* and send the changes as your next prompt, for
  example "also cover an empty password", or attach a source file it should read.
  The revised plan is asked about again. A slash command, or switching to Ask
  mode, drops the plan. The test file is an edit with a diff. Each Gradle compile
  and test run is an execute tool call with its output streamed. The final message
  reports the results and any suspected bugs.
- **`/doc`** shows one edit tool call per file. Its progress shows the batch being
  documented, and when the file is done it shows the diff for you to approve.
  Batches that change code, not just comments, are dropped before you see the
  diff.
- **`/compile`** compiles the modules of the files in the chat, or every module
  with `all` or when no files are in the chat. Each Gradle run is an execute tool
  call. Errors in any file count. They are shown as the message, and then you are
  asked *Ask the model to fix them?*. In Agent mode the agent does the fixing.

**Stop** ends a command and kills a running Gradle process with everything it
started. Edits the command already made are kept, and the model is told on the
next prompt which files they were. There is no `/undo` here: revert them in the
editor or with git.

## Not available

Not available here: the other slash commands (`/undo`, `/add`, `/run`, ...),
images, reopening old sessions, and MCP servers passed by the editor (ignored).
In Code mode, lint, compile checks and tests run after edits as usual. See
[Automatic checks](checks.md). In Agent mode the model runs them itself, with
`run_command`.

## Install

    pip install -e .          # from this checkout; re-run it after pulling, for new commands
    which agent-acp           # the absolute path the editor needs

Editors start agents without your shell's environment, so put the settings in
`~/.config/agent-cli/.env`, or in the `env` block of the editor's config below.
A minimal `.env`:

    AGENT_BASE_URL=http://localhost:8000/v1
    AGENT_MODEL=qwen

See [Configuration](configuration.md) for the rest. A `.env` in the directory the
editor starts the agent in takes precedence over the global one.

## Zed

In `settings.json` (*Zed → Settings → Open Settings*):

```json
{
  "agent_servers": {
    "agent-cli": {
      "type": "custom",
      "command": "/absolute/path/to/agent-acp",
      "args": [],
      "env": {
        "AGENT_BASE_URL": "http://localhost:8000/v1",
        "AGENT_MODEL": "qwen"
      }
    }
  }
}
```

Open the Agent Panel, then start a new thread with **agent-cli** from the **+**
menu. Zed's log (*zed: open log*) shows what the agent writes to stderr.

## JetBrains IDEs (IntelliJ IDEA, PyCharm, ...)

JetBrains IDEs read their ACP agents from `~/.jetbrains/acp.json`. Create the
file, or add to its `agent_servers`:

```json
{
  "agent_servers": {
    "agent-cli": {
      "command": "/absolute/path/to/agent-acp",
      "args": [],
      "env": {
        "AGENT_BASE_URL": "http://localhost:8000/v1",
        "AGENT_MODEL": "qwen"
      }
    }
  }
}
```

Then pick **agent-cli** in the AI Chat tool window's agent selector. You can also
open the file from that selector's *Add Custom Agent* item. Restart the chat after
editing the file.

## Android Studio

Android Studio is built on IntelliJ. It uses the same `~/.jetbrains/acp.json` as
the other JetBrains IDEs above, through the JetBrains AI Assistant plugin. Use a
version whose AI chat lists custom agents. The project's Gradle setup works as in
the terminal: compile checks and ktlint run after edits. See
[Kotlin / Android](android.md). For a corporate proxy or a Gradle that needs
`JAVA_HOME`, set those variables in the `env` block too.

## Troubleshooting

- **The agent doesn't start:** run `agent-acp` in a terminal. It should wait
  silently for input; Ctrl-D ends it. An import error there means the install is
  out of date: re-run `pip install -e .`.
- **Nothing comes back from the model:** check `AGENT_BASE_URL` and `AGENT_MODEL`
  in the config's `env`. Errors are shown in the chat.
- **Always in Code mode, with no mode picker** (Android Studio may not show one):
  set `"AGENT_ACP_MODE": "agent"` in the config's `env` and start a new session.
  An unknown value starts in Code mode and is reported on stderr.
- **To see the protocol traffic,** set `AGENT_ACP_LOG=1`. Every message in either
  direction is appended to `~/.config/agent-cli/acp.log`, masked as model requests
  are. See [Masking](redaction.md). The log holds the file contents and prompts you
  send, so turn it off again when you are done.
- stdout carries only protocol messages. Everything else, including `AGENT_DEBUG`
  output and the output of lint and test commands, goes to stderr, which editors
  keep in their logs.
