# coder: lightweight Aider-style assistant

A second command with Aider's workflow, built on the same HTTP client,
repo map and settings:

    coder src/billing/tax.py            # start with a file in the chat
    coder --ask                         # questions only, no edits
    coder -y --message "add docstrings" app/util.py   # one-shot

- You choose the files: /add puts their full contents in every request,
  /read adds reference-only files, /drop removes them.
- The repo map summarises everything else (files in the chat are excluded).
- The model edits with SEARCH/REPLACE blocks in plain text. Matching tolerates
  whitespace and indentation mistakes; failed blocks are sent back with the
  closest real lines so the model can fix them (AGENT_MAX_REFLECTIONS, default 2).
- If the model names a repo file that isn't in the chat, coder offers to add
  it and re-send your request.
- /micro <request> runs the request through the [micro-agent loop](micro.md).
- /cd [folder] switches to another folder (see [Switching folders](folders.md)).
- Edits keep a file's line endings (LF, CRLF or mixed), BOM and missing final
  newline, and /undo restores its exact bytes. Files that aren't UTF-8 text can't be
  edited, here or in agent-ui: /read them, or convert them to UTF-8 first.
- /undo also reverts the edits of a request you stopped with Ctrl-C. Ctrl-D at a
  yes/no question means no.
- /undo, /diff, /run <cmd> (optionally share output), /tokens, /map, /clear, /reset.
- /lint runs syntax checks (see [Automatic checks](checks.md)); /test runs AGENT_TEST_CMD; /autotest on|off toggles auto-test after edits.
- /review [target] reviews code changes (see [Code review](review.md)).
- /debt lists deliberate shortcuts (see [Change style](style.md)).
- /notes shows the project notes file.
- AGENT_CONTEXT_CHARS (default: no limit): set a char budget to cap context —
  then the oldest history is dropped to stay under it, you're warned if the
  files alone are too big, and /review splits per file past 50% of the budget.
  Left unset or set to 0/inf/infinite/none/unlimited, nothing is trimmed.
