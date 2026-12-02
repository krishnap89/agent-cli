# Change style: smallest complete change

coder and the `/micro` Editor add a short set of rules to their system prompt,
adapted from the MIT-licensed [ponytail](https://github.com/DietrichGebert/ponytail)
skill by Dietrich Gebert: make the smallest change that fully solves the request,
reuse existing helpers, no speculative options or reformatting, prefer deleting,
add a test with new branching logic, mark shortcuts, and end with a `Risk:` line.

    AGENT_STYLE=full   # default: all rules (8 lines)
    AGENT_STYLE=lite   # 3 lines: smallest change, don't touch unrelated code, Risk line
    AGENT_STYLE=off    # no rules (the baseline for measuring diff size)

**Risk note.** Every coder or `/micro` reply that edits files ends with one line
built from facts, plus the model's own `Risk:` line (which is removed from the
reply above so it isn't shown twice):

    Risk: lint ok, compile ok · tests not run · 1 caller not updated: MainActivity.onCreate (app/src/main/java/com/example/app/MainActivity.kt:23) · model: callers must pass force

"not compiled" means only lint ran (no Gradle compile check for these files).
"callers not updated" lists calls, from files the edit didn't touch, into
functions whose declaration line changed, plus calls to a function the edit
removed or renamed (found by name, so only names no other function in the project
has). Kotlin, Swift and TS/JS only: the code graph's languages, and the graph is
not loaded when no changed file is one of them. The model's line is the latest
`Risk:` line from the reply or its lint/test fix rounds; `Risk:` lines inside code
blocks are ignored. Replies that edit nothing (a question back to you) get no note.

**Shortcuts.** When the model knowingly takes a shortcut it is asked to leave a
comment `shortcut: <limit>, <when to upgrade>` (`;` also separates the parts).
`/debt` (coder and agent, or `agent debt [dir]`) lists them by file, scanning the
repo map's source files; a marker inside a string literal or docstring is ignored.
For example:

    2 shortcuts in 1 file:
    core/data/src/main/java/com/example/data/UserRepository.kt
         25  in-memory only  ->  upgrade: when the app runs more than one process
         31  no eviction  ->  upgrade: (no upgrade trigger given)

**Measuring diff size.** `python -m agent_cli.evaldiff` runs each task in
`evals/diffsize/tasks.json` (8 small edits on the Kotlin, TS/JS and Swift test
fixtures, each in a temp copy) once per style against your model server and prints
changed lines (+/-) per task, with the total change against the first style:

    python -m agent_cli.evaldiff                         # off (before) vs full (after), coder
    python -m agent_cli.evaldiff --styles off,lite,full --micro --repeat 3
