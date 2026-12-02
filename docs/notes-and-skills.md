# Project notes and skills

## Project notes
Create an AGENT.md (or CONVENTIONS.md, .agent/notes.md) in your project root
to give the model persistent instructions (coding style, architecture notes,
etc.). Notes are included in every request.

    agent --init-notes      # generate AGENT.md from your codebase
    coder --init-notes
    /notes                  # show the current notes in the REPL

    AGENT_NOTES=1           # enable/disable (default: on)
    AGENT_NOTES_FILE=path   # override the default file search
    AGENT_NOTES_CHARS=3000  # max chars of notes included in context

## Skills
Skills are reusable instruction sets that live in your project at
`.agent/skills/<name>/SKILL.md`. Each SKILL.md has front matter:

    ---
    name: kotlin-style
    description: Kotlin coding conventions
    triggers:
      - kotlin
      - style
      - convention
    ---
    Your markdown instructions here.

Skills you want in every folder go in `~/.config/agent-cli/skills/<name>/SKILL.md`
(the same layout). Both folders are read; a project skill replaces a global
skill with the same name, and `/skills` marks global ones with "(global)".
Set AGENT_GLOBAL_SKILLS_DIR to use another global folder, or set it empty to
turn global skills off.

Skills are loaded at startup in both `agent` and `coder`. For each user
message, the top 1–2 skills whose trigger/description words match are
auto-selected and injected as context (the model doesn't choose skills).

    /skills              list loaded skills
    /skill <name>        pin a skill (stays active until /skill off)
    /skill off           unpin the current skill
    /tokens              shows skill size in the context budget

    AGENT_SKILL_CHARS=4000  # max chars per skill (default 4000)
