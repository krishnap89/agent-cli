# Configuration

Every setting is an environment variable. They are read once, at startup, from
the environment and from the first `.env` found: `./.env`, else
`~/.config/agent-cli/.env`. Variables already set in the environment win over
`.env`. [.env.example](../.env.example) lists them with comments.

## Server and model

| Variable | Default | What it does |
|---|---|---|
| `AGENT_BASE_URL` | `http://localhost:8000/v1` | OpenAI-compatible server |
| `AGENT_MODEL` | `qwen` | model name, as the server reports it at `/v1/models` |
| `AGENT_API_KEY` | `not-needed` | sent as a bearer token when set |
| `AGENT_MAX_TOKENS` | `4096` | max tokens per reply |
| `AGENT_TEMPERATURE` | `0.2` | |
| `AGENT_TIMEOUT` | `300` | seconds per request (when streaming: per gap between chunks) |
| `AGENT_STREAM` | `1` | stream replies, which avoids gateway 504s |
| `AGENT_RETRIES` | `3` | retries on 429/502/503/504 and dropped connections |
| `AGENT_MAX_TURNS` | `30` | model calls per agent request |
| `AGENT_THINKING` | unset | unset = server default, `0` = Qwen3 thinking off, `1` = on |
| `AGENT_SHOW_THINKING` | `1` | show a one-line gist of the model's reasoning before each reply |
| `AGENT_KEEP_SPECIAL_TOKENS` | `1` | sends vLLM `skip_special_tokens: false`, so Qwen's `<tool_call>` markup isn't stripped; set `0` for servers that reject it |
| `AGENT_TOOL_FORMAT` | `xml` | `action` for models that return nothing for `<tool_call>` markup, `native` for OpenAI-style function calling; `--format`, `/format` or `/model <name> <format>` change it while running ([Tool calling](tool-calling.md)) |
| `AGENT_EXTRA_BODY` | unset | JSON merged into every request, e.g. `'{"top_p": 0.8}'` |

## Several models

| Variable | Default | What it does |
|---|---|---|
| `AGENT_AUTO_MODEL` | `0` | when `1`, the [micro-agent loop](micro.md) runs each role on the model `AGENT_MODEL_MAP` gives it instead of `AGENT_MODEL` |
| `AGENT_MODEL_MAP` | unset | JSON `{role: model}`; roles are Locator, Planner, Editor, Fixer, Reviewer, Summarizer. A `"default"` key sets the model for any unnamed role, else such roles use `AGENT_MODEL`; a `"pii"` key names the local model used by [strict masking](redaction.md) |

For example:

    AGENT_MODEL_MAP='{"Editor":"code-model","Fixer":"code-model","Planner":"reason-model","Locator":"fast-model","Reviewer":"review-model"}'

## Output and debugging

| Variable | Default | What it does |
|---|---|---|
| `AGENT_USAGE` | `1` | after each turn, show tokens in and out and output speed (below) |
| `AGENT_DEBUG` | `0` | print raw server responses |
| `AGENT_HTTP_LOG` | unset | append every HTTP request and reply to this file, bearer token redacted, secrets masked |
| `AGENT_ACP_LOG` | unset | `1`: `agent-acp` appends every protocol message, masked, to `~/.config/agent-cli/acp.log` ([Editors](acp.md)) |
| `AGENT_INTENT_ROUTING` | `1` | send plain-language requests like "add tests for Foo" to /test-gen or /doc, after a y/n question; `0` sends every message to the normal loop |

With `AGENT_USAGE=1` a turn ends with a line like:

    done in 6.2s, 3 tool calls · ↑ 12.3k (9.1k cached) ↓ 840 · 38 tok/s

When streaming, the counts are asked for with `stream_options.include_usage`; if
the server rejects that field, it stops asking. `~` marks counts guessed from the
reply length because the server sent none. tok/s is output tokens over the time
from the first token to the last, so a long prompt doesn't lower it.

## Feature settings

| Variables | Where |
|---|---|
| `AGENT_STYLE` | [Change style](style.md) |
| `AGENT_LINT*`, `AGENT_TEST_*`, `AGENT_AUTO_TEST`, `AGENT_CHECK_OUTPUT_CHARS`, `AGENT_MAX_FIX_ATTEMPTS` | [Automatic checks](checks.md) |
| `AGENT_CONTEXT_CHARS`, `AGENT_MAX_REFLECTIONS` | [coder](coder.md) |
| `AGENT_MAP`, `AGENT_MAP_CHARS`, `AGENT_GRAPH_RANK`, `AGENT_GRAPH_CHARS` | [Repo map and code graph](repo-map-and-graph.md) |
| `AGENT_FIX_ROUNDS`, `AGENT_REVIEW_ROUNDS`, `AGENT_GRAPH_FACTS` | [Micro-agent loop](micro.md) |
| `AGENT_REDACT*` | [Masking secrets and personal data](redaction.md) |
| `AGENT_NOTES*`, `AGENT_SKILL_CHARS`, `AGENT_GLOBAL_SKILLS_DIR` | [Project notes and skills](notes-and-skills.md) |
| `AGENT_ANDROID*`, `AGENT_COMPILE*`, `AGENT_GRADLE_ARGS`, `AGENT_KTLINT` | [Kotlin / Android](android.md) |
| `AGENT_JIRA_*` | [Jira](jira.md) |
| `AGENT_TESTGEN_*` | [Test generation](test-gen.md) |
| `AGENT_DOC_*` | [KDoc / Javadoc generation](doc-gen.md) |
