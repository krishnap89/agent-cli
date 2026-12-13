# Tool calling

There are three formats: `xml` (the default) and `action` are written as text, so
they need no server support; `native` uses the server's OpenAI-style function
calling.

## How tool calling works without server support
Tool calls are read from three places, so they work whatever the server does:
the text (`<tool_call>{json}</tool_call>`, or the XML form newer Qwen models use:
`<tool_call><function=search><parameter=pattern>Auth</parameter></function></tool_call>`),
and native `tool_calls` if the server's tool parser is enabled.

If the agent says "Model returned an empty reply twice" and the model "only
produced thinking text", the tool call was generated but removed by the server.
Keep AGENT_KEEP_SPECIAL_TOKENS=1 (the default).

1. System prompt lists tools and the <tool_call>{json}</tool_call> format.
2. Model replies with text; `stop=["<tool_response>"]` prevents it from
   inventing results.
3. agent.py extracts the JSON, runs the tool, and sends output back as a
   user message wrapped in <tool_response>.
4. Malformed JSON is reported back to the model so it can retry.
5. A reply with no tool call ends the turn. <think> blocks are stripped.

A call runs only if it can be read whole. Text inside a call's values (file
content, commands) is never run as a call. The `<function=...>` form needs every
closing tag and can't carry call tags inside a value; such content, and anything
containing `<tool_response>` (the stop string), must be sent as JSON with `<`
written as `\u003c`, which the error tells the model.

## Native format
`xml` and `action` work with any server because the calls are plain text. When the
server has its own tool parser (OpenAI, vLLM with `--enable-auto-tool-choice`,
llama.cpp with `--jinja`, ...) you can use OpenAI-style function calling instead:
set AGENT_TOOL_FORMAT=native, start with `agent --format native`, or run
`/format native` (or `/model <name> native`).

- The tools go in the request's `tools` field (with `tool_choice: "auto"`), so the
  system prompt neither lists them nor teaches a call syntax.
- The model's calls come back as `tool_calls`. They are kept in the history with
  their ids, and each result goes back as a `{"role": "tool", "tool_call_id": ...}`
  message.
- A call the server leaves in the text (`<tool_call>...</tool_call>`) still runs: it
  is given an id and stored as a native call, so the history stays valid.
- Arguments that are not valid JSON are answered with an error on that call's id,
  so the model can send the call again.
- If the server answers 400 because it has no tool support, the agent tells you to
  switch back with `/format xml` or `/format action`.

The terminal shows calls the same way in every format.

## Action format
For models that return nothing for the `<tool_call>` markup, use the action format.
Set AGENT_TOOL_FORMAT=action, start with `agent --format action`, or switch while
running:

    /format                     # show the current format
    /format action              # switch now
    /model nemotron action      # switch model and format together
    /model qwen3-coder xml
    /model gemma                # model only: the format stays

Switching clears the agent history (like /chat and /agent), because calls written in
the old format would lead the model back to it. The format, like the model, is the
same in every /cd folder. When a model sends empty replies twice in the xml format,
the agent suggests `/format action`.

The model then writes `ACTION name key=value` lines and gets results back in an
action-response block; the text the agent sends says "action" instead of "tool".

`write_file` takes only `path=` on its ACTION line, then the whole file between a
`<<<CONTENT` line and a `CONTENT>>>` line. If the end of the file is unclear
(no closing marker, or a repeated one) nothing is written, nothing after it is
run, and the model is told why. To show the markers inside a file, indent them.
A `run_command` of several lines goes under a bare `ACTION run_command` line,
between `<<<COMMAND` and `COMMAND>>>`, with the same rules. A one-line command
that needs more lines (heredoc, trailing `\`, open quote) is refused, and nothing
after it is run. The same goes for an unknown action or JSON that doesn't parse.
`edit_file` follows the same rules for its `<<<OLD` ... `OLD` and `<<<NEW` ... `NEW`
blocks.

Skills should name actions such as `write_file` without showing call syntax, so
that they work in both formats.

## Approvals and cut-off replies
The approval prompt and diff preview show invisible characters as codes such as
`\x1b`. Enter means yes only for a short action with nothing hidden in it; for
the others (over 500 chars or 10 lines, or with such characters) type `y`.

When a reply is cut off (token limit, or the stream closed early) a call that may
be incomplete is not run, and the model is asked to send it again. In action
format that is always the reply's last action.
