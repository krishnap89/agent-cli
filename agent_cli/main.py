import dataclasses
from pathlib import Path
from typing import TYPE_CHECKING, List, Optional

import typer
from rich.console import Console

from .agent import Agent
from .config import TOOL_FORMATS, Config
from .folders import Folders
from .input_reader import read_message, set_completer, was_erased
from .mentions import expand as expand_mentions
from .llm import list_models, switch_model
from . import redact
from .notes import find_notes, load_notes, notes_exist, gather_init_info, INIT_PROMPT
from .review import collect_material, material_branch_note, build_review_messages, build_merge_messages, needs_split, split_material_by_file, split_material_by_commit
from .skills import Skill, load_skills, select_skills, format_skill_context, list_skills_display
from .turns import prompt_header
from .term import safe_markup
from .version import VERSION_OPTION
from .writing import handle as handle_writing

if TYPE_CHECKING:
    from .coder import Coder

cli = typer.Typer(add_completion=False)
console = Console()


@dataclasses.dataclass
class _Session:
    """What the agent REPL keeps for one folder."""
    cfg: Config
    agent: Agent
    skills: List[Skill]
    pinned_skill: Optional[Skill] = None
    coder: Optional["Coder"] = None  # built on first use of a pipeline


def _split_model_arg(arg: str):
    """'/model qwen action' -> ('qwen', 'action'). A format word counts only after a
    name, so a model that happens to be called 'action' can still be picked."""
    words = arg.split()
    if len(words) >= 2 and words[-1] in TOOL_FORMATS:
        return " ".join(words[:-1]), words[-1]
    return arg.strip(), None


def _set_format(cfg: Config, agent: Agent, fmt: str) -> None:
    """Switch the tool-call format now: the agent gets a new system prompt."""
    if fmt == cfg.tool_format:
        console.print(f"[dim]Tool format: {fmt} (unchanged)[/dim]")
        return
    cfg.tool_format = fmt
    cleared = agent.sync_format()
    note = " [dim](history cleared)[/dim]" if cleared else ""
    console.print(f"[green]Tool format: {fmt}[/green]{note}")


def _new_session(cfg: Config, chat_only: bool) -> _Session:
    return _Session(cfg, Agent(cfg, chat_only=chat_only), load_skills(cfg.workdir))


def app() -> None:
    """Console entry point. `agent graph ...` goes to the code-graph CLI
    (its own argparse subcommands); everything else is the typer app."""
    import sys
    if len(sys.argv) > 1 and sys.argv[1] == "graph":
        from .graph.cli import run as run_graph
        sys.exit(run_graph(sys.argv[2:]))
    if len(sys.argv) > 1 and sys.argv[1] == "debt":
        from .debt import main as debt_main
        sys.exit(debt_main(sys.argv[2:]))
    if len(sys.argv) > 1 and sys.argv[1] == "scan":
        from .redact import scan_main
        sys.exit(scan_main(sys.argv[2:]))
    cli()


@cli.command()
def main(
    prompt: Optional[str] = typer.Argument(None, help="One-shot task. Omit for interactive mode."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Auto-approve writes and commands."),
    model: Optional[str] = typer.Option(None, "--model", "-m"),
    base_url: Optional[str] = typer.Option(None, "--base-url", "-u", help="OpenAI-compatible endpoint"),
    tool_format: Optional[str] = typer.Option(
        None, "--format", "-f", help="Tool-call format: xml, action or native (default AGENT_TOOL_FORMAT)."),
    workdir: Path = typer.Option(Path.cwd(), "--dir", "-d"),
    check: bool = typer.Option(False, "--check", help="Test the server and list models."),
    chat_only: bool = typer.Option(False, "--chat", "-c", help="Chat only: no tools, no file access."),
    show_map: Optional[str] = typer.Option(None, "--map", help='Print the repo map and exit. Use --map "" or --map "query".'),
    init_notes: bool = typer.Option(False, "--init-notes", help="Generate AGENT.md project notes."),
    review: Optional[str] = typer.Option(None, "--review", help="Review changes and exit."),
    version: bool = VERSION_OPTION,
):
    cfg = Config(workdir=workdir.resolve(), auto_approve=yes)
    if model:
        cfg.model = model
    if base_url:
        cfg.base_url = base_url
    if tool_format:
        if tool_format not in TOOL_FORMATS:
            raise typer.BadParameter(f"use {' or '.join(TOOL_FORMATS)}", param_hint="--format")
        cfg.tool_format = tool_format
    redact.set_reporter(redact.rich_reporter(console))
    if check:
        try:
            models = list_models(cfg)
            console.print(f"[green]Server OK[/green] at {cfg.base_url}")
            for m in models:
                console.print(f"  - {m}")
        except Exception as e:
            console.print(f"[red]Cannot reach {cfg.base_url}: {e}[/red]")
        return

    if show_map is not None:
        from .repomap import RepoMap
        rm = RepoMap(cfg.workdir)
        with console.status("[dim]indexing...[/dim]"):
            total, parsed = rm.build()
        console.print(f"[dim]{total} files indexed ({parsed} parsed, rest from cache)[/dim]\n")
        console.print(rm.render(query=show_map, budget=cfg.map_chars), markup=False, highlight=False)
        return

    redact.startup_notice(cfg)
    if init_notes:
        _do_init_notes(cfg)
        return

    if review is not None:
        _do_review(cfg, review)
        return

    base_cfg = dataclasses.replace(cfg)  # for /cd: Coder() changes cfg for its own folder
    session = _new_session(cfg, chat_only)
    agent, skills = session.agent, session.skills

    # The test-gen / doc-gen pipelines live on Coder. The agent command builds
    # one lazily (it detects Android and indexes, so we avoid that cost unless a
    # pipeline is actually invoked) and reuses it across calls in that folder.

    def _get_coder():
        if session.coder is None:
            from .coder import Coder
            session.coder = Coder(cfg)
        return session.coder

    def _prepare(text: str) -> str:
        """Inline any @file mentions, then append skill context."""
        text, notes = expand_mentions(text, cfg.workdir)
        for note in notes:
            color = "dim" if note.startswith("attached") else "yellow"
            console.print(f"[{color}]{note}[/{color}]")
        return _augment_with_skills(text)

    def _augment_with_skills(text: str) -> str:
        """Append skill context to the user message for the agent."""
        if session.pinned_skill is not None:
            active = [session.pinned_skill]
        else:
            active = select_skills(skills, text) if skills else []
        if not active:
            return text
        parts = [text]
        for skill in active:
            skill_text = format_skill_context(skill, cfg.skill_chars)
            parts.append("\n\n" + skill_text)
            if session.pinned_skill is None:
                console.print(f"[dim]Skill: {safe_markup(skill.name)}[/dim]")
        return "".join(parts)

    def _route_or_ask(text: str) -> None:
        """Send `text` to a pipeline if it's a test/doc request, else the agent."""
        from .intent import route as route_intent
        if not agent.chat_only and route_intent(cfg, _get_coder(), text, console):
            return
        agent.ask(_prepare(text))

    if prompt:
        _route_or_ask(prompt)
        return

    console.print(f"[bold]agent[/bold] · {cfg.model} @ {cfg.base_url} · {cfg.tool_format} format · {cfg.workdir}")
    if cfg.notes_enabled:
        notes_path, notes_text = load_notes(cfg.workdir, cfg.notes_file, cfg.notes_chars)
        if notes_path:
            console.print(f"[dim]Project notes: {notes_path.name} ({len(notes_text):,} chars)[/dim]")
    if skills:
        console.print(f"[dim]Skills: {len(skills)} loaded[/dim]")
    console.print(f"[dim]Mode: {agent.mode_name}. "
                  "/chat = chat only, /agent = use tools, /cd \\[folder] = switch folder, /micro <request> = micro-agent edit loop, "
                  "/analyze <request> = read-only code analysis doc, "
                  "/review \\[target] = code review, "
                  "/test-gen <class> = generate tests, /doc <target> = generate docs, "
                  "/map \\[query] = build repo map, /notes = show notes, /skills = list skills, "
                  "/model \\[name] \\[xml|action] = switch model, /format \\[xml|action] = tool-call format, /clear = reset, /exit = quit.\n"
                  "Writing: /grammar, /rephrase, /tone <style>, /email, /slack — each takes text "
                  '(inline or a """ block).\n'
                  '""" starts/ends a multi-line message; pastes are kept together.[/dim]\n')
    from .completer import AgentCompleter
    # '/' shows the command menu; '@' completes a repo file path. The file list
    # comes from `git ls-files` (list_files needs no repo-map build) and is
    # fetched lazily on first '@' and cached by the completer.
    def use_completer() -> None:
        set_completer(AgentCompleter(files_fn=lambda: agent.tools.repo_map.list_files()))

    use_completer()
    folders = Folders(base_cfg, session, lambda c: _new_session(c, chat_only))
    turn = 0
    while True:
        try:
            color = "blue" if agent.chat_only else "green"
            text = read_message(f"[bold {color}]{agent.mode_name}[/bold {color}]"
                                f"[dim] {folders.label}[/dim]"
                                f"[bold {color}] › [/bold {color}]", erase=True).strip()
        except (EOFError, KeyboardInterrupt):
            break
        if not text:
            continue
        if text in ("/exit", "/quit"):
            break
        try:
            # Reprint the message as a numbered header so prompts stand out when
            # scrolling back (and "#7" is something to search for). If the input
            # method left the typed text on screen, print just the rule.
            turn += 1
            console.print(prompt_header(turn, text if was_erased() else None, agent.mode_name, color,
                                        path=folders.short_path))
            if text.split(None, 1)[0] == "/cd":
                switched = folders.cd(text[3:])
                if switched:
                    session = switched
                    cfg, agent, skills = session.cfg, session.agent, session.skills
                    use_completer()
                    if agent.sync_format():  # the format is shared; this session had the other
                        console.print(f"[dim]Tool format here is now {cfg.tool_format} "
                                      "(this folder's history cleared).[/dim]")
                continue
            if folders.is_missing():
                continue
            if text in ("/chat", "/agent"):
                agent.set_mode(text == "/chat")
                console.print(f"[dim]Switched to {agent.mode_name} mode (history cleared).[/dim]")
                continue
            if text.startswith("/map"):
                query = text[4:].strip()
                rm = agent.load_map()
                console.print(rm.render(query=query, budget=cfg.map_chars), markup=False, highlight=False)
                if rm.files:
                    if not cfg.use_map:
                        note = "not added to the model's context (AGENT_MAP=0)"
                    elif agent.chat_only:
                        note = "the model gets it when you switch to /agent"
                    else:
                        note = "added to the model's context; run /map again to refresh"
                    console.print(f"[dim]Repo map: {len(rm.files)} files indexed, {note}.[/dim]")
                continue
            if text.startswith("/review"):
                target = text[7:].strip()
                _do_review(cfg, target)
                continue
            if text == "/debt":
                from .debt import find_shortcuts, format_debt
                console.print(format_debt(find_shortcuts(cfg.workdir)), markup=False, highlight=False)
                continue
            if text == "/skills":
                console.print(list_skills_display(skills))
                continue
            if text.startswith("/skill ") or text == "/skill":
                arg = text[7:].strip() if text.startswith("/skill ") else ""
                if not arg or arg == "off":
                    session.pinned_skill = None
                    console.print("[dim]Skill unpinned.[/dim]")
                else:
                    match = [s for s in skills if s.name == arg]
                    if match:
                        session.pinned_skill = match[0]
                        console.print(f"[dim]Skill pinned: {match[0].name}[/dim]")
                    else:
                        console.print(f"[yellow]No skill named '{arg}'. Use /skills to list.[/yellow]")
                continue
            if text == "/notes":
                if cfg.notes_enabled:
                    notes_path, notes_text = load_notes(cfg.workdir, cfg.notes_file, cfg.notes_chars, warn_once=False)
                    if notes_path:
                        console.print(f"[dim]Notes file: {notes_path}[/dim]")
                        console.print(notes_text, markup=False, highlight=False)
                    else:
                        console.print("[dim]No project notes file found. Create one with:\n"
                                      "  agent --init-notes\n"
                                      "Or create AGENT.md in the project root.[/dim]")
                else:
                    console.print("[dim]Project notes disabled (AGENT_NOTES=0).[/dim]")
                continue
            if text == "/model" or text.startswith("/model "):
                name, fmt = _split_model_arg(text[6:])
                if not name:
                    console.print(f"[dim]Tool format: {cfg.tool_format}[/dim]")
                switch_model(cfg, name, console)
                if fmt:
                    _set_format(cfg, agent, fmt)
                continue
            if text == "/format" or text.startswith("/format "):
                fmt = text[7:].strip()
                if not fmt:
                    console.print(f"[dim]Tool format: {cfg.tool_format}. "
                                  f"Switch with /format {'|'.join(TOOL_FORMATS)}.[/dim]")
                elif fmt not in TOOL_FORMATS:
                    console.print(f"[yellow]Usage: /format {'|'.join(TOOL_FORMATS)}[/yellow]")
                else:
                    _set_format(cfg, agent, fmt)
                continue
            if text.split(None, 1)[0] in ("/grammar", "/rephrase", "/tone", "/email", "/slack"):
                # Split off the command word; the rest (which may begin on the next
                # line, e.g. a """ block) is the text to transform. split(None, 1)
                # splits on the first run of any whitespace, newlines included.
                parts = text.split(None, 1)
                cmd = parts[0]
                arg = parts[1] if len(parts) > 1 else ""
                handle_writing(cfg, cmd, arg.strip())
                continue
            if text == "/clear":
                agent.reset()
                console.print("[dim]History cleared.[/dim]")
                continue
            if text.startswith("/micro"):
                arg = text[len("/micro"):].strip()
                if not arg:
                    console.print("[yellow]Usage: /micro <request>[/yellow]")
                elif agent.chat_only:
                    console.print("[yellow]/micro needs tools; switch to agent mode (/agent) first.[/yellow]")
                else:
                    _get_coder().micro(_prepare(arg))
                continue
            if text.startswith("/analyze"):
                arg = text[len("/analyze"):].strip()
                if not arg:
                    console.print("[yellow]Usage: /analyze <request>[/yellow]")
                elif agent.chat_only:
                    console.print("[yellow]/analyze needs tools; switch to agent mode (/agent) first.[/yellow]")
                else:
                    _get_coder().analyze(_prepare(arg))
                continue
            if text.startswith("/test-gen"):
                arg = text[len("/test-gen"):].strip()
                parts = arg.split()
                if not parts:
                    console.print("[yellow]Usage: /test-gen <class|file> \\[method][/yellow]")
                else:
                    _get_coder().test_gen(parts[0], parts[1] if len(parts) > 1 else "")
                continue
            if text.startswith("/doc"):
                arg = text[len("/doc"):].strip()
                doc_update = "--update" in arg
                doc_target = arg.replace("--update", "").strip()
                if not doc_target:
                    console.print("[yellow]Usage: /doc <class|file|folder> [--update][/yellow]")
                else:
                    _get_coder().doc_gen(doc_target, update_mode=doc_update)
                continue
            if text.startswith("/"):
                # Reached here with a leading slash means no command above matched,
                # so it's a typo'd/unknown command (e.g. /grammer). Warn instead of
                # silently sending it to the model as a chat message.
                unknown = text.split(None, 1)[0]
                console.print(f"[yellow]Unknown command: {unknown}[/yellow]")
                console.print("[dim]Commands: /chat /agent /cd /micro /analyze /review /debt /test-gen /doc /map /notes "
                              "/skills /skill /model /format /clear /exit · writing: /grammar /rephrase "
                              "/tone /email /slack"
                              "\nTo send a message starting with '/', rephrase it.[/dim]")
                continue
            _route_or_ask(text)
            console.print()
        except KeyboardInterrupt:  # stops the command, not the REPL and its sessions
            console.print("\n[yellow]Interrupted.[/yellow]\n")


def _do_review(cfg: Config, target: str) -> None:
    """Run a code review using the model."""
    from .agent import show, THINK_RE
    try:
        material, files, desc = collect_material(cfg.workdir, target)
    except ValueError as e:
        console.print(f"[yellow]{e}[/yellow]")
        return

    is_commits = target.strip() == "commits"
    split = needs_split(material, cfg.context_chars)
    split_label = ", split per commit" if is_commits and split else (", split per file" if split else "")
    console.print(f"[dim]Reviewing {desc}: {len(material):,} chars{split_label}[/dim]")

    from .llm import chat as llm_chat, LLMError

    def _call(messages):
        # type: (list) -> Optional[str]
        try:
            with console.status("[dim]waiting for model...[/dim]"):
                reply = llm_chat(cfg, messages)
        except LLMError as e:
            console.print(f"[red]{e}[/red]")
            return None
        return THINK_RE.sub("", reply.content).strip()

    if is_commits and split:
        commit_chunks = split_material_by_commit(material)
        findings = []  # type: List[str]
        branch_note = material_branch_note(material)  # whole diff: tests may be in another chunk
        for i, (header, chunk) in enumerate(commit_chunks):
            console.print(f"[dim]  [{i + 1}/{len(commit_chunks)}] {header}[/dim]")
            msgs = build_review_messages(chunk, f"commit {header}", branch_note)
            text = _call(msgs)
            if text is None:
                return
            findings.append(f"## {header}\n{text}")
        if len(findings) > 1:
            console.print("[dim]  Merging findings...[/dim]")
            merge_msgs = build_merge_messages(findings)
            review_text = _call(merge_msgs)
        else:
            review_text = findings[0] if findings else None
    elif split:
        chunks = split_material_by_file(material)
        findings = []
        branch_note = material_branch_note(material)  # whole diff: tests may be in another chunk
        for i, (fname, chunk) in enumerate(chunks):
            console.print(f"[dim]  [{i + 1}/{len(chunks)}] {fname}[/dim]")
            msgs = build_review_messages(chunk, fname, branch_note)
            text = _call(msgs)
            if text is None:
                return
            findings.append(f"## {fname}\n{text}")
        if len(findings) > 1:
            console.print("[dim]  Merging findings...[/dim]")
            merge_msgs = build_merge_messages(findings)
            review_text = _call(merge_msgs)
        else:
            review_text = findings[0] if findings else None
    else:
        msgs = build_review_messages(material, desc)
        review_text = _call(msgs)

    if review_text:
        show(review_text)
    from .review import branching_note, branching_without_tests
    note = branching_note(branching_without_tests(material))
    if note:
        console.print(f"\n[yellow]{note}[/yellow] [dim]Add tests, e.g. with /test-gen <Class> "
                      "in coder (Kotlin).[/dim]")


def _do_init_notes(cfg: Config) -> None:
    """Generate AGENT.md by asking the model about the project."""
    from rich.prompt import Confirm as RichConfirm
    if notes_exist(cfg.workdir, cfg.notes_file):
        console.print("[yellow]A project notes file already exists. "
                      "Edit it directly or delete it first.[/yellow]")
        return

    from .repomap import RepoMap
    rm = RepoMap(cfg.workdir)
    with console.status("[dim]indexing repo...[/dim]"):
        rm.build()
    map_text = rm.render(budget=cfg.map_chars)
    info = gather_init_info(cfg.workdir, map_text)
    prompt = INIT_PROMPT.format(info=info)

    console.print("[dim]Asking the model to draft project notes...[/dim]")
    from .llm import chat as llm_chat, LLMError
    messages = [
        {"role": "system", "content": "You are a helpful assistant. Write concise, accurate project documentation."},
        {"role": "user", "content": prompt},
    ]
    try:
        with console.status("[dim]waiting for model...[/dim]"):
            reply = llm_chat(cfg, messages)
    except LLMError as e:
        console.print(f"[red]{e}[/red]")
        return

    draft = reply.content.strip()
    console.print("\n" + draft + "\n")

    if not RichConfirm.ask("Save as AGENT.md?", default=True):
        console.print("[dim]Not saved.[/dim]")
        return

    out = cfg.workdir / "AGENT.md"
    out.write_text(draft + "\n", encoding="utf-8")
    console.print(f"[green]Saved {out}[/green]")
    console.print("[dim]Review and edit it — the model drafted it from your code, "
                  "so check that it's accurate.[/dim]")


if __name__ == "__main__":
    app()
