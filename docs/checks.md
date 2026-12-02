# Automatic checks after edits

After applying edits, coder runs built-in lint (Python syntax, JSON validity,
XML well-formedness) and optionally a custom lint command and tests. Errors
are fed back to the model for automatic fixing (up to AGENT_MAX_FIX_ATTEMPTS
rounds, default 2).

    AGENT_LINT=1            # enable/disable built-in lint (default: on)
    AGENT_LINT_CMD="ruff check {files}"  # custom lint; {files} is replaced
    AGENT_LINT_CMD_KT="ktlint {files}"   # per-extension lint command
    AGENT_LINT_CMD_XML="xmllint {files}"  # (AGENT_LINT_CMD_<EXT>)
    AGENT_TEST_CMD="python -m pytest"    # test command for /test and auto-test
    AGENT_AUTO_TEST=1       # run tests after every edit (default: off)
    AGENT_TEST_TIMEOUT=600  # seconds before test command is killed
    AGENT_CHECK_OUTPUT_CHARS=4000  # max chars of check output sent to model
    AGENT_MAX_FIX_ATTEMPTS=2      # auto-fix rounds for lint/test failures

Per-extension lint commands (`AGENT_LINT_CMD_<EXT>`, e.g. `AGENT_LINT_CMD_KT`)
run on the changed files of that extension only. Lookup order per file:
`AGENT_LINT_CMD_<EXT>`, then `AGENT_LINT_CMD`, then built-in check.

While a test, lint, Gradle or shell command runs (here, in /run, and in agent's
`run_command`), a spinner shows the command and how long it has taken:
`⠼ running python -m pytest · 12s`.
