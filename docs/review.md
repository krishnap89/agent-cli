# Code review

Review code changes with a structured checklist. Works in both coder and agent.
Started or /cd'ed into a subfolder of a repo, it covers that subfolder only.

    /review                 # uncommitted changes (git diff HEAD + untracked)
    /review staged          # staged changes (git diff --cached)
    /review main            # changes vs a branch (git diff main...HEAD)
    /review abc123..def456  # between two commits (git diff abc123..def456)
    /review abc123 def456   # same, space-separated
    /review abc123..        # from a commit up to HEAD
    /review main...feature  # feature vs its merge-base with main
    /review app.py utils.py # specific files (no git needed); globs ok
    coder --review          # one-shot from command line
    coder --review staged
    agent --review main

Reviews check for: correctness, edge cases, error handling, security, resource
leaks, performance, readability, test coverage, and unnecessary code (anything
that could be deleted or re-implements an existing helper). Output is a numbered list
of findings with severity, location, problem, and fix suggestion. Large diffs
are split per file and findings merged automatically.

After a review, coder offers to add the reviewed files so you can follow up
with "fix 1 and 3" in code mode.

If the diff adds branching logic (`if`/`elif`/`else if`, `when`/`switch`/`case`/
`match`, `guard`, `catch`/`except`, ` ? : `) to source files and changes no test
file, the reviewer is told so (it reports it as a finding) and the terminal shows
`New branching logic without a test change: Foo.kt (+3 branches).` On an Android
project with a Kotlin file flagged, coder offers to run `/test-gen <Class>`
(with `-y` it only prints the command).
