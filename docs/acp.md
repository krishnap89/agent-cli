# Editors (Agent Client Protocol)

`agent-acp` runs coder inside an editor's AI chat over the
[Agent Client Protocol](https://agentclientprotocol.com), version 1. The editor
starts it and talks JSON-RPC on its stdin and stdout. Your model server and every
`AGENT_*` setting work as in the terminal.

What you get:

- **Two modes**, picked in the editor's chat: **Code** (the default) edits files,
  **Ask** only answers.
- **Streamed answers**, with the model's thinking shown apart, where the editor
  shows thoughts.
- **Each edit is a diff you approve.** Every SEARCH/REPLACE block becomes a tool
  call with a diff. It is written only after you choose *Allow*, and *Reject*
  tells the model the file is unchanged. Edits go through the editor's buffers,
  unsaved changes included, when the editor offers that. Otherwise they go to disk.
- **Files you mention** (`@file`, or dragged into the prompt) are added to the
  chat as editable files. When the model asks for other files, you are asked
  whether to add them.
- **Stop** cancels the turn, including a pending approval.

Not available here: slash commands (`/undo`, `/review`, `/test-gen`, ...),
images, reopening old sessions, and MCP servers passed by the editor (ignored).
Lint, compile checks and tests run after edits as usual. See
[Automatic checks](checks.md).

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
- **To see the protocol traffic,** set `AGENT_ACP_LOG=1`. Every message in either
  direction is appended to `~/.config/agent-cli/acp.log`, masked as model requests
  are. See [Masking](redaction.md). The log holds the file contents and prompts you
  send, so turn it off again when you are done.
- stdout carries only protocol messages. Everything else, including `AGENT_DEBUG`
  output and the output of lint and test commands, goes to stderr, which editors
  keep in their logs.
