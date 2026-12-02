# Switching folders (`/cd`)

Works in coder and agent. The prompt shows the active folder's name. agent also
puts the path in the header above each message (`#2 · agent · ~/work/billing · 14:39`),
shortened from the left in a narrow terminal (`…/billing`).

    /cd ../billing      # a path, relative to the active folder (~ and quotes work)
    /cd                 # current folder's full path, then the last 10 used (* = active)
    /cd 2               # that number in the list
    /cd billing         # a recent folder, by name

A number from the list comes first, then a path, then a name (write `./2` for a
folder called 2). Numbers keep their meaning until you show the list again. If
several recent folders share a name, coder lists their paths and stays put.

- Each folder gets its own session the first time you switch to it: files in the
  chat, history, mode, undo, repo map, project notes and skills. It starts in the
  mode you launched with (`--ask`, `--chat`). Sessions live in memory until you exit:
  Ctrl-C during a command only stops that command, but at the prompt it exits.
- The recent list is saved in `~/.config/agent-cli/folders.json`, shared by coder
  and agent. One-shot runs (`--message`, `agent "task"`...) don't add to it.
- Commands, tools and checks run in the active folder: /run, /test, /lint, /review...
  In a subfolder of a repo, /review covers that subfolder's changes only.
- /model, /autotest and `-y` apply to all folders. Settings from the environment
  and `.env` (including AGENT_TEST_CMD) are read once, at startup.
- `.agentignore` and `.agent/redact*` are read from the active folder only, so
  a parent's rules don't apply in its subfolders; /cd warns when there are some.
- /undo restores whole files. If two sessions cover the same file (a folder and
  its subfolder), undoing in one also drops later edits made in the other.
