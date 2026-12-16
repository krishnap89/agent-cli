"""coder: a lightweight Aider-style coding assistant for local OpenAI-compatible LLMs.

Workflow (same idea as Aider):
- You /add the files to work on; their full contents are sent with each request.
- A repo map summarises the rest of the codebase so the model knows what exists.
- The model edits by writing SEARCH/REPLACE blocks in plain text (no tool calling).
- Edits are applied immediately; failed blocks are sent back for the model to fix.
- /cd switches folder; each folder keeps its own session.
- /undo reverts the last set of edits, /run runs a command and can share its output.
"""
import dataclasses
import fnmatch
import glob
import re
import subprocess
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Dict, Iterator, List, Optional, Sequence, Tuple

import typer
from rich.console import Console
from rich.markup import escape
from rich.syntax import Syntax

from .agent import THINK_RE, show
from .busy import running
from .android import (
    detect_android, compile_tasks, run_gradle, parse_kotlin_errors,
    format_kotlin_errors, format_detected_modules, is_offline_dependency_error,
    is_build_config_file, map_file_to_module, module_display_name, run_ktlint,
)
from .checks import builtin_lint, custom_lint, ext_lint_cmd, relative_paths, run_tests, truncate_output
from .config import Config, UNLIMITED_CHARS
from .mathtext import plain_math
from .notes import find_notes, gather_init_info, load_notes, notes_exist, INIT_PROMPT
from .skills import load_skills, select_skills, format_skill_context, list_skills_display, Skill
from .review import (
    collect_material, split_material_by_file, split_material_by_commit,
    build_review_messages, build_merge_messages, needs_split, REVIEW_SYSTEM,
    branching_without_tests, branching_note, material_branch_note,
)
from .folders import Folders
from .editblock import EditBlock, EditError, HEAD_RE, UPDATED_RE, apply_edit, parse_edit_blocks, unified_diff
from .term import safe_markup
from .input_reader import Confirm, read_message, set_completer
from .intent import route as route_intent
from .llm import LLMError, chat, list_models, switch_model
from . import redact, textfile
from .repomap import RepoMap
from .risk import CheckFacts, callers_not_updated, model_risk_line, risk_note, strip_risk_line
from .style import with_style
from .ui import UI, TerminalUI
from .usage import TurnUsage
from .testgen import (
    resolve_target, detect_test_setup, classify_class, check_required_libs,
    has_suspend_funs, has_flow_or_viewmodelscope, has_constructor_deps,
    collect_context, find_test_examples, find_test_helpers, test_file_path,
    build_plan_prompt, build_write_prompt, compile_test_task, run_test_task,
    find_junit_xml, parse_junit_xml, format_report, parse_bug_classifications,
    _package_from_file,
)
from .version import VERSION_OPTION

console = Console()
_ui = TerminalUI(lambda: console, lambda: Confirm)  # this module's console, as before

# ---- Prompts -------------------------------------------------------------------------

CODE_SYSTEM = """Act as an expert software developer. The user asks for changes to their code.
If a request is ambiguous, ask a question instead of guessing.

Once you understand the request:
1. Briefly explain the change.
2. Make the change with SEARCH/REPLACE blocks, as described below.

# SEARCH/REPLACE block format
1. The file path alone on a line, exactly as shown in the chat.
2. An opening fence with the language, e.g. ```python
3. The line: <<<<<<< SEARCH
4. The existing lines to find. They must match the file EXACTLY, character for
   character, including indentation, comments and blank lines.
5. The line: =======
6. The new lines that replace them.
7. The line: >>>>>>> REPLACE
8. A closing fence: ```

Rules:
- Keep blocks small: the lines that change plus 1-3 lines around them, enough to
  make the match unique. Never copy a whole long file into SEARCH.
- Only the first match is replaced. Use several blocks for several changes.
- Only edit files that were added to the chat. If you need to see or edit another
  file, name its path, ask the user to add it, and stop.
- To create a new file, use an empty SEARCH section.
- To delete code, use an empty REPLACE section.

# Example
User: In greet.py, make hello() take a name.

Assistant: I'll add a `name` parameter and use it in the message.

greet.py
```python
<<<<<<< SEARCH
def hello():
    print("Hello!")
=======
def hello(name):
    print(f"Hello, {name}!")
>>>>>>> REPLACE
```
"""

ASK_SYSTEM = """Act as an expert software developer. Answer the user's questions about
their code clearly and concisely. Use the files and the repo map you are given.
Do NOT write SEARCH/REPLACE blocks and do not claim to have changed files. If you
need to see a file that is not in the chat, name its path and ask the user to add it.
"""

_FENCE_BLOCK_RE = re.compile(r"(?:^|\n)[ \t]*(```|~~~)[^\n]*\n(.*?)\n[ \t]*\1", re.DOTALL)


def extract_code_block(text: str) -> Optional[str]:
    """Return the single fenced code block's contents, or None.

    Used as a fallback when the model answered a new-file request with a plain
    ```fenced``` block instead of a SEARCH/REPLACE block. We only trust it when
    the reply has exactly one block, so prose that quotes several snippets is
    never mistaken for the whole file.
    """
    blocks = _FENCE_BLOCK_RE.findall(text)
    if len(blocks) != 1:
        return None
    body = blocks[0][1].strip("\n")
    return body or None


# Lines that plausibly begin a Kotlin/Java source file. Used to recognise the
# body when a model dumps a file with neither fences nor SEARCH/REPLACE.
_SOURCE_START_RE = re.compile(
    r"^\s*(package\b|import\b|@\w|public\b|internal\b|private\b|open\b|abstract\b|"
    r"sealed\b|data\b|class\b|object\b|interface\b|enum\b|fun\b)")


def extract_file_after_header(text: str, path: str) -> Optional[str]:
    """Recover a file body a model wrote as `path <code>` with no code fence.

    Some models answer a new-file request with the file path followed directly
    by raw source (no ``` fence, no SEARCH/REPLACE). We find the path in the
    reply and, if what follows looks like source, return it. Anchored on the
    known path so ordinary prose is never treated as a file.
    """
    basename = path.rsplit("/", 1)[-1]
    # The path/basename can appear first in a prose sentence ("...the existing
    # Foo.kt file.") before the real header. Try every occurrence and take the
    # first whose following text actually looks like source.
    for needle in (path, basename):
        start = 0
        while True:
            hit = text.find(needle, start)
            if hit == -1:
                break
            start = hit + len(needle)
            body = text[start:].lstrip(" :`\"'\n\t")
            body = re.sub(r"^(```|~~~)[^\n]*\n", "", body).strip("\n")  # drop a fence if present
            first = body.splitlines()[0] if body else ""
            if _SOURCE_START_RE.match(first):
                return body
    return None


LANGS = {".py": "python", ".js": "javascript", ".ts": "typescript", ".tsx": "tsx",
         ".jsx": "jsx", ".java": "java", ".go": "go", ".rs": "rust", ".rb": "ruby",
         ".php": "php", ".cs": "csharp", ".kt": "kotlin", ".c": "c", ".h": "c",
         ".cpp": "cpp", ".swift": "swift", ".sh": "bash", ".md": "markdown",
         ".json": "json", ".yml": "yaml", ".yaml": "yaml", ".html": "html", ".css": "css",
         ".sql": "sql", ".toml": "toml"}

HELP = """Commands:
  /add <files|globs>   add files the model can edit
  /read <files>        add read-only reference files
  /drop [files]        remove files (no args = all)
  /ls                  list files in the chat
  /ask <question>      one question without edits (or /mode ask)
  /code <request>      one request with edits (or /mode code)
  /mode ask|code       switch mode
  /micro <request>     run the request through the micro-agent loop
  /analyze <request>   read-only: analyse code and write a doc under docs/analysis/
  /jira-plan <KEY>     read-only: read a Jira issue and list ordered subtasks
  /diff                show the last edits
  /undo                undo the last edits
  /cd [folder]         switch folder by path, number or name (no args = recent folders)
  /run <command>       run a command; optionally share output with the model
  /lint [files]        run lint on files (default: all editable files)
  /test                run AGENT_TEST_CMD and show results
  /autotest on|off     toggle auto-test after edits
  /compile [all]       run Gradle compile check on modules of files in chat
  /modules             list detected modules and file-to-module mapping
  /review [target]     review changes (uncommitted, staged, commits, branch, A..B range, files)
  /debt                list `shortcut: <limit>, <when to upgrade>` comments by file
  /test-gen <class>    generate unit tests for a Kotlin class
  /doc <target>        add KDoc/Javadoc to Kotlin or Java declarations (class, file, folder)
  /skills              list available skills
  /skill <name>        pin a skill (stays active until /skill off)
  /skill off           unpin the current skill
  /notes               show project notes file
  /map [query]         show the repo map
  /tokens              estimate context usage
  /model [name]        show or switch the model (no name: list server models)
  /clear               clear chat history (keep files)
  /reset               drop all files and clear history
  /help, /exit
Multi-line: paste directly, or wrap in \"\"\" lines."""


def _looks_like_source_path(text: str) -> bool:
    """True if the plan-step input looks like a file path rather than a command
    or free-text revision instruction."""
    text = text.strip()
    if not text or " " in text:
        return False
    return text.endswith((".kt", ".java")) or "/" in text


def _type_in_sources(type_name: str, sources: List[str]) -> bool:
    """True if a path in sources appears to define type_name (by filename)."""
    for src in sources:
        stem = src.rsplit("/", 1)[-1].rsplit(".", 1)[0]
        if stem == type_name:
            return True
    return False


class Refusal(str):
    """An edit error that asking the model again can't fix."""


def cannot_edit(rel: str, why: str) -> str:
    return f"Can't edit {rel}: {why}."


class Coder:
    ui: UI = _ui
    _ui_given: Optional[UI] = None
    # /review offers to add the reviewed files to the chat (off where there is no chat of files)
    offer_reviewed_files = True
    # /test-gen asks about the plan once; a front end may ask again after each revision
    plan_asks_again = False

    def __init__(self, cfg: Config, mode: str = "code", ui: Optional[UI] = None):
        self.cfg = cfg
        self.ui = ui or _ui
        # What helpers get: None lets each keep its own console (e.g. show()'s,
        # which leaves :codes: alone), a given UI gets everything.
        self._ui_given = ui
        self.root = cfg.workdir.resolve()
        self.mode = mode
        self.editable: Dict[str, None] = {}   # ordered sets of repo-relative paths
        self.read_only: Dict[str, None] = {}
        self.history: List[dict] = []
        self._turn_usage: Optional[TurnUsage] = None  # set while send() runs
        self.undo_stack: List[Dict[str, Optional[bytes]]] = []  # exact bytes, None = new file
        self._undo_owner: Optional[dict] = None  # the `changed` dict of the newest step
        self.last_diffs: List[str] = []
        self.last_checks = CheckFacts()
        self.repo_map = RepoMap(self.root) if cfg.use_map else None
        self._all_files: Optional[List[str]] = None
        self.android_info = detect_android(self.root, cfg.android)
        if self.android_info is not None and not cfg.compile_enabled:
            cfg.compile_enabled = "on"
        self.skills = load_skills(self.root)
        self._pinned_skill: Optional[Skill] = None
        self.last_finish = ""  # finish_reason of the latest model reply ("length": cut off)

    # ---- files -------------------------------------------------------------------

    def _rel(self, path: str) -> str:
        p = (self.root / path).resolve()
        if not p.is_relative_to(self.root):
            raise ValueError(f"{path} is outside the project")
        return p.relative_to(self.root).as_posix()

    def all_files(self) -> List[str]:
        if self._all_files is None:
            try:
                out = subprocess.run(["git", "ls-files", "--cached", "--others", "--exclude-standard"],
                                     cwd=self.root, capture_output=True, text=True, timeout=30)
                files = out.stdout.splitlines() if out.returncode == 0 else []
            except (OSError, subprocess.SubprocessError):
                files = []
            if not files and self.repo_map:
                files = self.repo_map.list_files()
            self._all_files = files
        return self._all_files

    def add(self, patterns: List[str], read_only: bool = False) -> None:
        target = self.read_only if read_only else self.editable
        for pat in patterns:
            matches = sorted(glob.glob(str(Path(glob.escape(str(self.root))) / pat), recursive=True))
            matches = [m for m in matches if Path(m).is_file()]
            if not matches:
                if not read_only and not any(c in pat for c in "*?["):
                    if self.ui.confirm(f"{pat} doesn't exist. Create it?", default=False):
                        p = self.root / pat
                        p.parent.mkdir(parents=True, exist_ok=True)
                        p.touch()
                        matches = [str(p)]
                if not matches:
                    similar = [f for f in self.all_files() if Path(pat).name.lower() in f.lower()][:5]
                    hint = f" Did you mean: {', '.join(similar)}" if similar else ""
                    self.ui.say(f"[red]No file matches {pat}.{hint}[/red]")
                    continue
            for m in matches:
                try:
                    rel = self._rel(m)
                except ValueError as e:
                    self.ui.say(f"[red]{e}[/red]")
                    continue
                refused = redact.check_file(self.root, rel)
                if refused:
                    self.ui.say(f"[red]{refused}[/red]")
                    continue
                why = None if read_only else textfile.problem(self.root / rel)
                if why:
                    self.ui.say(f"[red]{safe_markup(cannot_edit(rel, why))}[/red] "
                                "[dim]Use /read to add it read-only.[/dim]")
                    continue
                self.editable.pop(rel, None)
                self.read_only.pop(rel, None)
                target[rel] = None
                kind = "read-only" if read_only else "editable"
                self.ui.say(f"[dim]Added {rel} ({kind})[/dim]")

    def drop(self, patterns: List[str]) -> None:
        if not patterns:
            self.editable.clear()
            self.read_only.clear()
            self.ui.say("[dim]Dropped all files.[/dim]")
            return
        for pat in patterns:
            gone = [f for f in list(self.editable) + list(self.read_only)
                    if f == pat or fnmatch.fnmatch(f, pat) or f.endswith("/" + pat)]
            for f in gone:
                self.editable.pop(f, None)
                self.read_only.pop(f, None)
                self.ui.say(f"[dim]Dropped {f}[/dim]")
            if not gone:
                self.ui.say(f"[yellow]{pat} is not in the chat.[/yellow]")

    def list_files(self) -> None:
        if not self.editable and not self.read_only:
            self.ui.say("[dim]No files in the chat. Use /add <file>.[/dim]")
        for f in self.editable:
            self.ui.say(f"  {f}")
        for f in self.read_only:
            self.ui.say(f"  {f} [dim](read-only)[/dim]")

    def _file_block(self, rel: str) -> str:
        refused = redact.check_file(self.root, rel)
        if refused:
            return f"{rel}\n({refused})\n"
        try:
            text = self._read_text(self.root / rel)
        except OSError as e:
            return f"{rel}\n(could not read: {e.strerror})\n"
        fence = "```"
        while fence in text:
            fence += "`"
        lang = LANGS.get(Path(rel).suffix.lower(), "")
        return f"{rel}\n{fence}{lang}\n{text}{'' if text.endswith(chr(10)) else chr(10)}{fence}\n"

    # ---- prompt assembly ------------------------------------------------------------

    def _get_active_skills(self, query: str) -> List[Skill]:
        """Return skills to inject: pinned skill, or auto-selected from message."""
        if self._pinned_skill is not None:
            return [self._pinned_skill]
        if self.skills:
            return select_skills(self.skills, query)
        return []

    def _context_messages(self, query: str) -> List[dict]:
        msgs = []
        if self.cfg.notes_enabled:
            _, notes_text = load_notes(self.root, self.cfg.notes_file,
                                       self.cfg.notes_chars, warn_once=False)
            if notes_text:
                msgs += [
                    {"role": "user", "content": "Project notes from the developer. Follow them:\n\n" + notes_text},
                    {"role": "assistant", "content": "Ok, I'll follow these project notes."},
                ]
        active_skills = self._get_active_skills(query)
        for skill in active_skills:
            skill_text = format_skill_context(skill, self.cfg.skill_chars)
            msgs += [
                {"role": "user", "content": "Follow these skill instructions:\n\n" + skill_text},
                {"role": "assistant", "content": f"Ok, I'll follow the {skill.name} skill instructions."},
            ]
            if self._pinned_skill is None:
                self.ui.say(f"[dim]Skill: {skill.name}[/dim]")
        if self.repo_map is not None:
            self.repo_map.build()
            in_chat = set(self.editable) | set(self.read_only)
            q = query + " " + " ".join(Path(f).stem for f in in_chat)
            rmap = self.repo_map.render(query=q, budget=self.cfg.map_chars, exclude=in_chat)
            msgs += [
                {"role": "user", "content": "Here is a map of other files in this repository. "
                 "It is a summary only; ask me to add a file if you need to see or edit it.\n\n" + rmap},
                {"role": "assistant", "content": "Ok, I'll use the map to find relevant code."},
            ]
        if self.read_only:
            body = "\n".join(self._file_block(f) for f in self.read_only)
            msgs += [
                {"role": "user", "content": "Here are READ-ONLY files for reference. Do not edit them.\n\n" + body},
                {"role": "assistant", "content": "Ok, I won't edit those."},
            ]
        if self.editable:
            body = "\n".join(self._file_block(f) for f in self.editable)
            msgs += [
                {"role": "user", "content": "These files are in the chat. Their contents below are "
                 "current; trust them over anything earlier in the conversation.\n\n" + body},
                {"role": "assistant", "content": "Ok, any edits will be based on these exact contents."},
            ]
        else:
            msgs += [
                {"role": "user", "content": "No files have been added to the chat yet."},
                {"role": "assistant", "content": "Ok. If I need files, I'll ask you to add them."},
            ]
        return msgs

    def build_messages(self, query: str) -> List[dict]:
        system = with_style(CODE_SYSTEM, self.cfg.style) if self.mode == "code" else ASK_SYSTEM
        context = self._context_messages(query)
        fixed = len(system) + sum(len(m["content"]) for m in context)
        # Drop the oldest history until everything fits the budget.
        history = list(self.history)
        while history and fixed + sum(len(m["content"]) for m in history) > self.cfg.context_chars:
            history.pop(0)
        if len(history) < len(self.history) and not getattr(self, "_warned_trim", False):
            self.ui.say("[dim](older chat history left out to fit the context budget)[/dim]")
            self._warned_trim = True
        if history and history[0]["role"] == "assistant":
            history.pop(0)
        if fixed > self.cfg.context_chars:  # never true when unlimited
            self.ui.say(f"[yellow]Files in the chat are about {fixed // 4} tokens, over the "
                        f"budget of ~{self.cfg.context_chars // 4}. /drop some files or use "
                        "/read for reference-only ones.[/yellow]")
        return [{"role": "system", "content": system}] + context + history

    def token_report(self) -> None:
        msgs = self.build_messages("")
        parts = [("system prompt", len(msgs[0]["content"]))]
        if self.cfg.notes_enabled:
            _, notes_text = load_notes(self.root, self.cfg.notes_file, self.cfg.notes_chars, warn_once=False)
            if notes_text:
                parts.append(("project notes", len(notes_text)))
        active_skills = self._get_active_skills("")
        for skill in active_skills:
            skill_text = format_skill_context(skill, self.cfg.skill_chars)
            parts.append((f"skill: {skill.name}", len(skill_text)))
        if self.repo_map is not None:
            parts.append(("repo map", len(msgs[1]["content"])))
        for f in list(self.editable) + list(self.read_only):
            parts.append((f, len(self._file_block(f))))
        parts.append(("chat history", sum(len(m["content"]) for m in self.history)))
        total = sum(n for _, n in parts)
        for name, n in parts:
            self.ui.say(f"  ~{n // 4:>6} tokens  {name}")
        budget = "no limit" if self.cfg.context_chars >= UNLIMITED_CHARS else f"~{self.cfg.context_chars // 4}"
        self.ui.say(f"  ~{total // 4:>6} tokens  TOTAL (budget {budget})")

    # ---- talking to the model ---------------------------------------------------------

    def _call_model(self, messages: List[dict]) -> Optional[str]:
        try:
            with self.ui.status("[dim]waiting for model...[/dim]") as status:
                def progress(phase, chars):
                    status.update(f"[dim]{phase}... ({chars} chars)[/dim]")

                def retry(err, attempt, wait):
                    self.ui.say(f"[yellow]{err.splitlines()[0][:150]}[/yellow]")
                    self.ui.say(f"[dim]Retrying in {wait:.0f}s (attempt {attempt + 1})...[/dim]")

                reply = chat(self.cfg, messages, on_progress=progress, on_retry=retry,
                             on_delta=self.ui.stream,
                             on_thought=self.ui.thought if self.ui.streams_thoughts else None)
        except LLMError as e:
            self.ui.say(f"[red]{e}[/red]")
            return None
        if self._turn_usage is not None:
            self._turn_usage.add(reply)  # _send prints the turn's total
        else:
            self._print_usage(TurnUsage.of(reply))
        text = THINK_RE.sub("", reply.content).strip()
        self.last_finish = reply.finish_reason
        if reply.finish_reason == "length":
            self.ui.say("[yellow](reply was cut off: raise AGENT_MAX_TOKENS)[/yellow]")
        return text

    def send(self, user_text: str, mode: Optional[str] = None, _resend: bool = False) -> None:
        old_mode = self.mode
        if mode:
            self.mode = mode
        outer = self._turn_usage is None  # a resend inside send() adds to the same total
        if outer:
            self._turn_usage = TurnUsage()
        try:
            self._send(user_text, _resend)
        finally:
            self.mode = old_mode
            if outer:
                usage, self._turn_usage = self._turn_usage, None
                self._print_usage(usage)

    def _print_usage(self, usage: "TurnUsage") -> None:
        line = usage.line() if self.cfg.usage else None
        if line:
            self.ui.say(f"[dim]{line}[/dim]", highlight=False)

    def _send(self, user_text: str, resend: bool) -> None:
        self._model_risks: List[str] = []
        self.history.append({"role": "user", "content": user_text})
        changed: Dict[str, Optional[str]] = {}
        for attempt in range(self.cfg.max_reflections + 1):
            text = self._call_model(self.build_messages(user_text))
            if text is None:
                self.history.pop()  # failed request: forget it
                return
            if not text:
                self.ui.say("[yellow]The model returned an empty reply.[/yellow]")
                self.history.pop()
                return
            self.history.append({"role": "assistant", "content": text})
            if self.mode == "code":
                self._model_risks.append(model_risk_line(text))
            self._display(strip_risk_line(text) if self.mode == "code" else text)
            if self.mode != "code":
                break
            blocks, problems = parse_edit_blocks(text, default_path=self._single_file())
            if not blocks and not problems:
                break
            errors = self._apply(blocks, changed) + problems
            if not errors:
                break
            if all(isinstance(e, Refusal) for e in errors):
                # Nothing to fix, but the model must not think it edited those files
                self.history.append({"role": "user", "content": "\n".join(errors)})
                self.history.append({"role": "assistant", "content": "Ok, those files are unchanged."})
                break
            if attempt == self.cfg.max_reflections:
                self.ui.say("[red]Some edits still failed; giving up on them.[/red]")
                break
            self.ui.say(f"[yellow]{len(errors)} edit(s) failed, asking the model to fix them...[/yellow]")
            feedback = "\n\n".join(errors)
            feedback += ("\n\nFix the failed SEARCH/REPLACE blocks above. Only resend the blocks "
                         "that failed; the others were already applied. Copy the SEARCH lines "
                         "exactly from the current file contents.")
            self.history.append({"role": "user", "content": feedback})

        if changed:
            self._run_checks_loop(changed, user_text)
            self._print_risk(changed)
            self.last_diffs = []
            for rel, old in changed.items():
                new = (self.root / rel).read_text(encoding="utf-8", errors="replace") if (self.root / rel).exists() else ""
                d = unified_diff(rel, old or "", new)
                if d:
                    self.last_diffs.append(d)
            if self.repo_map is not None:
                self._all_files = None

        if not resend:
            self._offer_mentioned_files(text or "", user_text, applied=bool(changed))

    def _print_risk(self, changed: Dict[str, Optional[str]]) -> None:
        """One-line risk note from check facts, graph callers and the model's
        latest Risk line. Advisory: a failure here must never lose the edit."""
        try:
            model_line = next((r for r in reversed(self._model_risks) if r), "")
            note = risk_note(self.last_checks, callers_not_updated(self.root, changed), model_line)
        except Exception as e:
            note = f"Risk: (note unavailable: {e})"
        self.ui.say(f"[dim]{escape(note)}[/dim]", highlight=False)

    def _single_file(self) -> Optional[str]:
        return next(iter(self.editable)) if len(self.editable) == 1 else None

    def _save_undo(self, changed: Dict[str, Optional[str]], rel: str, old: Optional[str]) -> None:
        """Call before each write, so an edit can be undone however its command ends.
        `changed` gets the old text, for diffs. The undo step gets the old bytes, as
        text can't restore line endings. One command (one `changed`) is one step."""
        if self._undo_owner is not changed or not self.undo_stack:
            self.undo_stack.append({})
            self._undo_owner = changed
        step = self.undo_stack[-1]
        if rel not in step:
            path = self.root / rel
            step[rel] = path.read_bytes() if path.exists() else None
        changed.setdefault(rel, old)

    def _apply(self, blocks, changed: Dict[str, Optional[str]],
               undo_step: Optional[Dict[str, Optional[str]]] = None) -> List[str]:
        """Apply blocks, noting old contents in `changed`. `undo_step` is for a
        command whose undo step spans several `changed` dicts (/doc)."""
        step = changed if undo_step is None else undo_step
        errors = []
        for b in blocks:
            try:
                rel = self._rel(b.path.strip())
            except ValueError as e:
                errors.append(f"Edit for {b.path} rejected: {e}")
                continue
            path = self.root / rel
            try:
                old = self._read_for_edit(path) if path.exists() else None
            except textfile.NotEditable as e:
                errors.append(self._refuse(rel, str(e)))
                continue
            if rel not in self.editable:
                if path.exists():
                    if self.cfg.auto_approve or self.ui.confirm(
                            f"The model wants to edit {rel}, which isn't in the chat. Allow?", default=True):
                        self.add([rel])
                    else:
                        errors.append(f"Edit for {rel} rejected: the user did not add it to the chat.")
                        continue
                elif not b.search.strip():
                    if not (self.cfg.auto_approve or self.ui.confirm(f"Create new file {rel}?", default=True)):
                        errors.append(f"Creating {rel} was rejected by the user.")
                        continue
                else:
                    errors.append(f"Edit for {rel} failed: that file does not exist.")
                    continue
            try:
                new = apply_edit(old or "", b.search, b.replace)
            except EditError as e:
                errors.append(f"SEARCH/REPLACE block for {rel} failed.\n{e}\n\nThe failed block was:\n"
                              f"<<<<<<< SEARCH\n{b.search}=======\n{b.replace}>>>>>>> REPLACE")
                continue
            try:
                data = textfile.encode(path, new)
            except textfile.NotEditable as e:
                errors.append(self._refuse(rel, str(e)))
                continue
            def record(rel=rel, old=old):
                changed.setdefault(rel, old)
                self._save_undo(step, rel, old)
            refused = self._write_edit(rel, old, new, data, record)
            if refused:
                errors.append(refused)
                continue
            if rel not in self.editable:
                self.editable[rel] = None
        return errors

    # Where edits read and write files. A front end with its own view of the files
    # (an editor with unsaved changes) overrides these.

    def _read_text(self, path: Path) -> str:
        """A file's text for the prompt."""
        return path.read_text(encoding="utf-8", errors="replace")

    def _read_for_edit(self, path: Path) -> str:
        """An existing file's text, with \\n endings, to apply an edit to. Raises NotEditable."""
        return textfile.read(path)

    def _write_edit(self, rel: str, old: Optional[str], new: str, data: bytes,
                    record) -> Optional[Refusal]:
        """Write one edit: `data` is `new` encoded with the file's own endings, `old`
        is None for a new file. Call record() just before writing (undo and diffs).
        Returns a Refusal if the edit was not written."""
        record()
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return None

    def _gradle(self, tasks: List[str], timeout: int) -> Tuple[bool, str]:
        """Run ./gradlew with these tasks. Returns (passed, output)."""
        return run_gradle(self.root, tasks, self.cfg.gradle_args, timeout, ui=self._ui_given)

    @contextmanager
    def _step(self, say: str, title: str, kind: str = "think",
              files: Sequence[str] = ()) -> Iterator[Callable[[str], None]]:
        """One stage of a command: a review chunk, a file being documented. The
        terminal prints `say`; an editor shows the stage as a tool call titled
        `title` (kind: read, think or edit) on `files`. Yields progress(text),
        a note on how the stage is going, which the terminal does not print."""
        if say:
            self.ui.say(f"[dim]{say}[/dim]")
        yield lambda text: None

    def _refuse(self, rel: str, why: str) -> Refusal:
        message = cannot_edit(rel, why)
        self.ui.say(f"[red]{safe_markup(message)}[/red]")
        return Refusal(message)

    def _display(self, text: str) -> None:
        """Show prose as markdown and edit blocks as compact syntax-highlighted code."""
        lines, out, i = text.splitlines(), [], 0
        # Convert math now: _show_prose drops the fences that mark code. Edit
        # blocks are blanked first, so a fence inside one can't hide the prose after it.
        masked, in_block = [], False
        for line in lines:
            in_block = in_block or bool(HEAD_RE.match(line))
            masked.append("" if in_block else line)
            in_block = in_block and not UPDATED_RE.match(line)
        prose = plain_math("\n".join(masked)).split("\n")
        while i < len(lines):
            if HEAD_RE.match(lines[i]):
                if out:
                    self._show_prose(out)
                    out = []
                block = []
                while i < len(lines):
                    block.append(lines[i])
                    if UPDATED_RE.match(lines[i]):
                        break
                    i += 1
                self.ui.say(Syntax("\n".join(block), "diff", theme="ansi_dark", word_wrap=True))
            else:
                out.append(prose[i])
            i += 1
        if out:
            self._show_prose(out)

    def _show_prose(self, lines: List[str]) -> None:
        text = "\n".join(lines)
        text = re.sub(r"(?m)^\s*(```|~~~)[\w+-]*\s*$\n?", "", text)  # fences around blocks
        if text.strip():
            show(text.strip(), math=False, ui=self._ui_given)

    def _offer_mentioned_files(self, reply: str, user_text: str, applied: bool) -> None:
        """If the model names repo files that aren't in the chat, offer to add them."""
        files = set(self.all_files())
        in_chat = set(self.editable) | set(self.read_only)
        by_name: Dict[str, List[str]] = {}
        for f in files:
            by_name.setdefault(Path(f).name, []).append(f)
        found = []
        for tok in re.findall(r"[\w./-]+\.[A-Za-z0-9]+", reply):
            tok = tok.strip("./")
            cand = tok if tok in files else (by_name.get(tok, [None])[0] if len(by_name.get(tok, [])) == 1 else None)
            if cand and cand not in in_chat and cand not in found:
                found.append(cand)
        if not found:
            return
        self.ui.say(f"[cyan]The model mentioned: {', '.join(found[:6])}[/cyan]")
        if self.ui.confirm("Add these files to the chat?", default=True):
            self.add(found[:6])
            if (not applied and any(f in self.editable for f in found[:6])
                    and self.ui.confirm("Re-send your request with these files?", default=True)):
                self.history = self.history[:-2] if len(self.history) >= 2 else []
                self.send(user_text, _resend=True)

    # ---- checks (lint + test) --------------------------------------------------------------

    def _run_checks_loop(self, changed: Dict[str, Optional[str]], user_text: str) -> None:
        """After edits are applied, run lint and optionally tests, feeding errors back."""
        self.last_checks = CheckFacts()
        if self.mode != "code" or not self.cfg.lint_enabled:
            self.ui.say(f"[green]Applied edits to {', '.join(changed)}[/green] [dim](/undo to revert)[/dim]")
            return

        changed_files = list(changed.keys())
        for fix_attempt in range(self.cfg.max_fix_attempts + 1):
            self.last_checks = CheckFacts()
            # --- lint (built-in + custom + per-ext) ---
            lint_errors = self.run_lint(changed_files)

            # --- ktlint (before compile) ---
            if not lint_errors and self.android_info is not None:
                ktlint_errs = run_ktlint(self.root, changed_files, self.cfg.ktlint_mode)
                if ktlint_errs:
                    lint_errors.extend(ktlint_errs)
            self.last_checks.lint = not lint_errors

            if lint_errors:
                err_text = "\n".join(lint_errors)
                if fix_attempt < self.cfg.max_fix_attempts:
                    self.ui.say(f"[yellow]Lint errors:[/yellow]\n{err_text}")
                    self.ui.say(f"[dim]Asking the model to fix it (attempt {fix_attempt + 1} "
                                f"of {self.cfg.max_fix_attempts})...[/dim]")
                    if not self._fix_with_model(err_text, "lint", changed, user_text):
                        return
                    continue
                else:
                    self.ui.say(f"[red]Lint errors remain after {self.cfg.max_fix_attempts} "
                                f"fix attempts:[/red]\n{err_text}")
                    self.ui.say(f"[green]Applied edits to {', '.join(changed)}[/green] "
                                f"[dim](/undo to revert)[/dim]")
                    return

            self.ui.say("[dim]Lint: passed[/dim]")

            # --- compile check (Gradle) ---
            compile_err = self._run_compile_check(changed_files, set(changed.keys()))
            if compile_err:
                if fix_attempt < self.cfg.max_fix_attempts:
                    self.ui.say(f"[dim]Asking the model to fix it (attempt {fix_attempt + 1} "
                                f"of {self.cfg.max_fix_attempts})...[/dim]")
                    if not self._fix_with_model(compile_err, "the compile check", changed, user_text):
                        return
                    continue
                else:
                    self.ui.say(f"[red]Compile errors remain after {self.cfg.max_fix_attempts} "
                                f"fix attempts.[/red]")
                    self.ui.say(f"[green]Applied edits to {', '.join(changed)}[/green] "
                                f"[dim](/undo to revert)[/dim]")
                    return

            # --- tests ---
            if not self.cfg.auto_test or not self.cfg.test_cmd:
                self.ui.say(f"[green]Applied edits to {', '.join(changed)}[/green] [dim](/undo to revert)[/dim]")
                return

            passed, output = run_tests(self.root, self.cfg.test_cmd, self.cfg.test_timeout,
                                       ui=self._ui_given)
            self.last_checks.tests = passed
            if passed:
                self.ui.say(f"[dim]Tests: {self.cfg.test_cmd} ... passed[/dim]")
                self.ui.say(f"[green]Applied edits to {', '.join(changed)}[/green] [dim](/undo to revert)[/dim]")
                return

            truncated = truncate_output(output, self.cfg.check_output_chars)
            if fix_attempt < self.cfg.max_fix_attempts:
                self.ui.say(f"[yellow]Tests failed:[/yellow]\n{truncated[-2000:]}")
                self.ui.say(f"[dim]Asking the model to fix it (attempt {fix_attempt + 1} "
                            f"of {self.cfg.max_fix_attempts})...[/dim]")
                if not self._fix_with_model(truncated, "the tests", changed, user_text):
                    return
                continue
            else:
                self.ui.say(f"[red]Tests still failing after {self.cfg.max_fix_attempts} "
                            f"fix attempts.[/red]")
                self.ui.say(f"[green]Applied edits to {', '.join(changed)}[/green] "
                            f"[dim](/undo to revert)[/dim]")
                return

        self.ui.say(f"[green]Applied edits to {', '.join(changed)}[/green] [dim](/undo to revert)[/dim]")

    def _run_compile_check(
        self,
        changed_files: List[str],
        changed_set: Optional[set],
    ) -> Optional[str]:
        """Run Gradle compile check if applicable. Returns error text for model or None.
        changed_set: the files the model changed, whose errors count; None: all errors count."""
        if self.cfg.compile_enabled != "on" or self.android_info is None:
            return None

        modules = self.android_info["modules"]
        tasks, is_build_config = compile_tasks(changed_files, modules, self.cfg.android_variant)
        if not tasks:
            return None

        task_desc = " ".join(tasks)
        self.ui.say(f"[dim]Compile: ./gradlew {task_desc}[/dim]")

        passed, output = self._gradle(tasks, self.cfg.compile_timeout)

        self.last_checks.compile = passed
        if passed:
            self.ui.say("[dim]Compile: passed[/dim]")
            return None

        if is_offline_dependency_error(output):
            self.ui.say(
                "[yellow]Compile failed due to missing dependencies in offline mode.\n"
                "Run one online build in Android Studio or remove --offline from "
                "AGENT_GRADLE_ARGS.[/yellow]"
            )
            self.last_checks.compile = None  # not verified
            return None

        errors, all_pre_existing = parse_kotlin_errors(
            output, self.root, changed_set or set(),
        )
        if changed_set is None:
            all_pre_existing = False

        if all_pre_existing and errors:
            files_str = ", ".join(sorted(set(e["file"] for e in errors if e["file"])))
            self.ui.say(
                f"[yellow]Compile errors in files you didn't change: {files_str}[/yellow]"
            )
            self.last_checks.compile = None  # not verified
            return None

        if errors:
            err_text = format_kotlin_errors(errors, self.root)
            self.ui.say(f"[yellow]Compile errors:[/yellow]\n{err_text}")
            return err_text

        # No e: lines found; send last 60 lines of output
        lines = output.splitlines()
        tail = "\n".join(lines[-60:])
        self.ui.say(f"[yellow]Compile failed:[/yellow]\n{tail[-2000:]}")
        return tail

    def _fix_with_model(self, error_text: str, what: str,
                        changed: Dict[str, Optional[str]], user_text: str) -> bool:
        """Send check errors to model for fixing. Returns True if model replied with edits."""
        truncated = truncate_output(relative_paths(error_text, self.root), self.cfg.check_output_chars)
        redact.note_untrusted(truncated, "log")
        feedback = (f"Your edits were applied, but {what} failed:\n\n{truncated}\n\n"
                    "Fix the problem with SEARCH/REPLACE blocks. The files in the chat "
                    "show their current contents, including your previous edits.")
        self.history.append({"role": "user", "content": feedback})
        text = self._call_model(self.build_messages(user_text))
        if text is None:
            return False
        self.history.append({"role": "assistant", "content": text})
        getattr(self, "_model_risks", []).append(model_risk_line(text))
        self._display(strip_risk_line(text))
        blocks, problems = parse_edit_blocks(text, default_path=self._single_file())
        if blocks or problems:
            errors = self._apply(blocks, changed) + problems
            if errors:
                self.ui.say(f"[yellow]{len(errors)} edit(s) failed during fix attempt.[/yellow]")
        return True

    def run_lint(self, files: Optional[List[str]] = None) -> List[str]:
        """Run lint checks on the given files. Returns list of error strings.

        Lookup order per file: AGENT_LINT_CMD_<EXT>, then AGENT_LINT_CMD, then built-in.
        """
        if files is None:
            files = list(self.editable.keys())

        by_ext = {}  # type: Dict[str, List[str]]
        builtin_files = []  # type: List[str]
        global_lint_files = []  # type: List[str]
        for f in files:
            ext = Path(f).suffix.lower()
            per_ext = ext_lint_cmd(ext)
            if per_ext:
                by_ext.setdefault(ext, []).append(f)
            else:
                builtin_files.append(f)
                global_lint_files.append(f)

        errors = builtin_lint(self.root, builtin_files)

        for ext, ext_files in by_ext.items():
            cmd = ext_lint_cmd(ext)
            if cmd:
                err = custom_lint(self.root, ext_files, cmd, ui=self._ui_given)
                if err:
                    errors.append(err)

        if self.cfg.lint_cmd and global_lint_files:
            custom_err = custom_lint(self.root, global_lint_files, self.cfg.lint_cmd, ui=self._ui_given)
            if custom_err:
                errors.append(custom_err)

        return errors

    def run_test(self) -> Optional[str]:
        """Run test command. Returns error output or None on success."""
        if not self.cfg.test_cmd:
            return None
        passed, output = run_tests(self.root, self.cfg.test_cmd, self.cfg.test_timeout,
                                   ui=self._ui_given)
        return None if passed else output

    # ---- review --------------------------------------------------------------------------

    def review(self, target: str = "") -> None:
        """Run a code review. Always uses ask mode; restores mode afterwards."""
        try:
            material, files, desc = collect_material(self.root, target)
        except ValueError as e:
            self.ui.say(f"[yellow]{e}[/yellow]")
            return

        budget = self.cfg.context_chars
        is_commits = target.strip() == "commits"
        split = needs_split(material, budget)
        split_label = ", split per commit" if is_commits and split else (", split per file" if split else "")
        mat_size = len(material)
        with self._step(f"Reviewing {desc}: {mat_size:,} chars{split_label}", f"Read {desc}",
                        "read", files) as progress:
            progress(f"{len(files)} file{'' if len(files) == 1 else 's'}, {mat_size:,} chars"
                     f"{split_label}" + "".join(f"\n- {f}" for f in files[:50]))

        if is_commits and split:
            review_text = self._review_split_commits(material, desc)
        elif split:
            review_text = self._review_split(material, desc)
        else:
            review_text = self._review_single(material, desc)

        if review_text is None:
            return

        show(review_text, ui=self._ui_given)

        self.history.append({"role": "user", "content": f"Review of {desc}"})
        self.history.append({"role": "assistant", "content": review_text})
        self._offer_test_gen(branching_without_tests(material))

        not_in_chat = [f for f in files
                       if f not in self.editable and f not in self.read_only]
        if not_in_chat and self.offer_reviewed_files:
            self.ui.say(f"\n[cyan]Reviewed files not in chat: {', '.join(not_in_chat[:10])}[/cyan]")
            if self.ui.confirm("Add them so you can ask for fixes?", default=True):
                self.add(not_in_chat[:10])

    def _offer_test_gen(self, flags: List[Tuple[str, int]]) -> None:
        """Flag new branching logic that came without a test change; offer /test-gen."""
        if not flags:
            return
        self.ui.say(f"\n[yellow]{branching_note(flags)}[/yellow]")
        classes = [Path(f).stem for f, _ in flags if f.endswith(".kt")]
        if not classes or self.android_info is None:
            self.ui.say("[dim]Consider adding tests for the new branches.[/dim]")
            return
        if self.cfg.auto_approve:
            self.ui.say(f"[dim]Generate tests with: /test-gen {classes[0]}[/dim]")
        elif self.ui.confirm(f"Generate tests now with /test-gen {classes[0]}?", default=False):
            self.test_gen(classes[0])

    def _review_single(self, material: str, desc: str) -> Optional[str]:
        """Send one review request."""
        messages = build_review_messages(material, desc)
        return self._call_model(messages)

    def _review_split(self, material: str, desc: str) -> Optional[str]:
        """Review per file, then merge."""
        chunks = split_material_by_file(material)
        if not chunks:
            return self._review_single(material, desc)

        findings = []  # type: List[str]
        branch_note = material_branch_note(material)  # whole diff: tests may be in another chunk
        for i, (fname, chunk) in enumerate(chunks):
            messages = build_review_messages(chunk, fname, branch_note)
            with self._step(f"  [{i + 1}/{len(chunks)}] {fname}", f"Review {fname}", "think", [fname]):
                text = self._call_model(messages)
            if text is None:
                return None
            findings.append(f"## {fname}\n{text}")

        if len(findings) == 1:
            return findings[0]

        self.ui.say("[dim]  Merging findings...[/dim]")
        merge_msgs = build_merge_messages(findings)
        return self._call_model(merge_msgs)

    def _review_split_commits(self, material: str, desc: str) -> Optional[str]:
        """Review per commit, then merge."""
        chunks = split_material_by_commit(material)
        if not chunks:
            return self._review_single(material, desc)

        findings = []  # type: List[str]
        branch_note = material_branch_note(material)  # whole diff: tests may be in another chunk
        for i, (header, chunk) in enumerate(chunks):
            messages = build_review_messages(chunk, f"commit {header}", branch_note)
            with self._step(f"  [{i + 1}/{len(chunks)}] {header}", f"Review commit {header}", "think"):
                text = self._call_model(messages)
            if text is None:
                return None
            findings.append(f"## {header}\n{text}")

        if len(findings) == 1:
            return findings[0]

        self.ui.say("[dim]  Merging findings...[/dim]")
        merge_msgs = build_merge_messages(findings)
        return self._call_model(merge_msgs)

    # ---- test-gen --------------------------------------------------------------------------

    def test_gen(self, target: str, method: str = "", auto_accept: bool = False,
                 revise: Optional[Tuple[str, str]] = None) -> None:
        """Generate unit tests for a Kotlin class. revise: (a plan shown earlier,
        the user's answer to it): continue from that plan instead of a new one."""
        if self.android_info is None:
            self.ui.say("[yellow]No Android/Gradle project detected.[/yellow]")
            return
        modules = self.android_info["modules"]

        # Build repo map if needed
        repo_map_files = {}  # type: Dict[str, Any]
        if self.repo_map is not None:
            self.repo_map.build()
            repo_map_files = self.repo_map.files

        # Step 1: Resolve
        try:
            rel, class_name, method, mod = resolve_target(
                self.root, target, method, repo_map_files, modules,
            )
        except ValueError as e:
            self.ui.say(f"[yellow]{e}[/yellow]")
            return

        mod_info = modules.get(mod, {})
        mod_path = mod_info.get("path", ".")
        self.ui.say(f"[dim]Target: {class_name} in {rel} (module {mod})[/dim]")

        # Step 3: Classify
        kind = classify_class(self.root / rel, class_name)
        if kind == "dao":
            self.ui.say("[yellow]DAO classes need instrumented or Robolectric tests; "
                        "out of scope for /test-gen.[/yellow]")
            return
        if kind == "ui":
            self.ui.say("[yellow]UI components (Activity, Fragment, Composable) need "
                        "UI/instrumented tests; out of scope for JVM unit tests.[/yellow]")
            return
        self.ui.say(f"[dim]Classification: {kind}[/dim]")

        # Step 2: Detect test setup
        setup = detect_test_setup(self.root, mod, modules)
        self.ui.say(f"[dim]Libraries: {', '.join(sorted(setup['libs'])) or '(none)'}[/dim]")

        needs_suspend = has_suspend_funs(self.root / rel) or has_flow_or_viewmodelscope(self.root / rel)
        needs_mock = has_constructor_deps(self.root / rel)
        missing = check_required_libs(setup["libs"], needs_suspend, needs_mock,
                                       setup["dsl"], setup.get("catalog"))
        if missing:
            for msg in missing:
                self.ui.say(f"[red]{msg}[/red]")
            if not self.cfg.testgen_allow_gradle_edit:
                self.ui.say("[dim]Set AGENT_TESTGEN_ALLOW_GRADLE_EDIT=1 to let the model add them.[/dim]")
                return

        # Determine test path
        t_path = test_file_path(self.root, mod_path, rel, class_name)
        existing_test = t_path if (self.root / t_path).is_file() else None
        self.ui.say(f"[dim]Test file: {t_path}[/dim]")
        why = textfile.problem(self.root / t_path)
        if why:
            self._refuse(t_path, why)
            return

        # Style examples and helpers
        examples = find_test_examples(
            self.root, mod_path, class_name, kind,
            max_examples=self.cfg.testgen_examples,
        )
        helpers = find_test_helpers(self.root, mod_path)

        # Dispatcher setup for ViewModel rule
        dispatcher_setup = "Dispatchers.setMain(StandardTestDispatcher()) in @Before / resetMain in @After"
        for h in helpers:
            if h["kind"] == "dispatcher-rule":
                dispatcher_setup = f"@get:Rule val {h['name'].lower()} = {h['name']}()"
                break

        # Notes
        notes_text = ""
        if self.cfg.notes_enabled:
            from .notes import load_notes
            _, notes_text = load_notes(self.root, self.cfg.notes_file,
                                       self.cfg.notes_chars, warn_once=False)

        # Step 4: Collect context. extra_sources holds paths the user adds at the
        # plan step to cover types we could not resolve, so the model sees their
        # real API instead of guessing.
        extra_sources = []  # type: List[str]

        def build_ctx() -> Tuple[str, List[str]]:
            base, unknown = collect_context(
                self.root, rel, class_name, method, kind, setup,
                examples, helpers, notes_text, existing_test,
                repo_map_files, self.cfg.context_chars,
                dispatcher_setup=dispatcher_setup,
            )
            for src in extra_sources:
                if redact.check_file(self.root, src):
                    continue  # refused when it was added
                try:
                    text = (self.root / src).read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                base += f"\n\n# Added source: {src}\n```kotlin\n{text}\n```"
            still_unknown = [t for t in unknown if not _type_in_sources(t, extra_sources)]
            return base, still_unknown

        ctx, unknown_types = build_ctx()

        # Step 5: Plan
        plan_prompt = build_plan_prompt(class_name, method, existing_test is not None)
        plan_messages = [
            {"role": "system", "content": ASK_SYSTEM},
            {"role": "user", "content": ctx + "\n\n" + plan_prompt},
        ]
        if revise is not None:
            plan_text = revise[0]
        else:
            self.ui.say("[dim]Generating test plan...[/dim]")
            plan_text = self._call_model(plan_messages)
            if plan_text is None:
                return
            show(plan_text, ui=self._ui_given)

        if unknown_types:
            names = ", ".join(unknown_types)
            self.ui.say(
                f"[yellow]Could not find source for: {names}.[/yellow] "
                "The model will have to guess their API. "
                "[dim]Add a path (e.g. app/src/.../ProductDetail.kt) at the prompt "
                "to supply it, or accept to let the model infer.[/dim]"
            )

        choice = revise[1].strip() if revise is not None else None
        if choice is None and self.cfg.testgen_plan and not auto_accept:
            choice = self._plan_choice(target, method, plan_text)
        while choice is not None:
            if choice.lower() in ("c", "cancel"):
                self._plan_cancelled(target, method, plan_text)
                return
            # A path to a source file: add it to context, drop it from unknowns,
            # and regenerate the plan so the model plans against the real type.
            refused = redact.check_file(self.root, choice) if choice and \
                _looks_like_source_path(choice) and (self.root / choice).is_file() else None
            if refused:
                self.ui.say(f"[red]{refused}[/red]")
                choice = ""
            if choice and _looks_like_source_path(choice) and (self.root / choice).is_file():
                extra_sources.append(choice)
                ctx, unknown_types = build_ctx()
                self.ui.say(f"[dim]Added {choice} to context. Regenerating plan...[/dim]")
                plan_messages = [
                    {"role": "system", "content": ASK_SYSTEM},
                    {"role": "user", "content": ctx + "\n\n" + plan_prompt},
                ]
                plan_text = self._call_model(plan_messages)
                if plan_text is None:
                    return
                show(plan_text, ui=self._ui_given)
            elif choice.lower() not in ("a", "accept", ""):
                # Revision loop
                revision_msg = [
                    {"role": "system", "content": ASK_SYSTEM},
                    {"role": "user", "content": ctx + "\n\n" + plan_prompt},
                    {"role": "assistant", "content": plan_text},
                    {"role": "user", "content": f"Revise the plan: {choice}"},
                ]
                plan_text = self._call_model(revision_msg)
                if plan_text is None:
                    return
                show(plan_text, ui=self._ui_given)
            else:
                break  # accepted
            if not (self.plan_asks_again and self.cfg.testgen_plan and not auto_accept):
                break
            choice = self._plan_choice(target, method, plan_text)

        # Step 6: Write tests
        changed = {}  # type: Dict[str, Optional[str]]
        write_prompt = build_write_prompt(setup["libs"], helpers, t_path, plan_text)
        write_system = CODE_SYSTEM

        # Ensure the test file's parent directory exists
        test_full = self.root / t_path
        test_full.parent.mkdir(parents=True, exist_ok=True)

        # Add test path as editable
        if t_path not in self.editable:
            self.editable[t_path] = None

        self.ui.say("[dim]Writing tests...[/dim]")
        self.history.append({"role": "user", "content": f"Generate tests for {class_name}"})

        # Build messages with context + write prompt
        write_messages = [
            {"role": "system", "content": write_system},
            {"role": "user", "content": ctx + "\n\n" + write_prompt},
        ]
        text = self._call_model(write_messages)
        if text is None:
            self.history.pop()
            return

        self.history.append({"role": "assistant", "content": text})
        self._display(text)

        blocks, problems = parse_edit_blocks(text, default_path=t_path)
        if not blocks and not problems:
            # Smaller models often skip the SEARCH/REPLACE format and just emit
            # the whole file: a single fenced block, or the path followed by raw
            # source. Recover it. For a new file that's an empty-SEARCH create;
            # for an existing one the SEARCH is the current contents, so
            # apply_edit overwrites the file wholesale.
            body = extract_code_block(text) or extract_file_after_header(text, t_path)
            if body:
                self.ui.say("[dim](model skipped the edit format; treating its "
                            "code as the full test file)[/dim]")
                full = self.root / t_path
                current = full.read_text(encoding="utf-8", errors="replace") if full.is_file() else ""
                blocks = [EditBlock(t_path, current, body + "\n")]
        if blocks or problems:
            # Restrict edits to the test file only
            filtered_blocks = []
            for b in blocks:
                try:
                    b_rel = self._rel(b.path.strip())
                except ValueError:
                    b_rel = b.path.strip()
                if b_rel != t_path:
                    feedback = f"You may only edit {t_path}. Block for {b_rel} rejected."
                    self.history.append({"role": "user", "content": feedback})
                    continue
                filtered_blocks.append(b)
            errors = self._apply(filtered_blocks, changed) + problems
            if errors:
                self.ui.say(f"[yellow]{len(errors)} edit(s) failed.[/yellow]")

        if not changed:
            self.ui.say("[yellow]No test file was created.[/yellow]")
            self.history.pop()
            self.history.pop()
            return

        # Step 7: Compile
        fix_rounds = 0
        compile_task = compile_test_task(mod, modules, self.cfg.android_variant)
        for fix_round in range(self.cfg.testgen_max_fix + 1):
            self.ui.say(f"[dim]Compile: ./gradlew {compile_task}[/dim]")
            passed, output = self._gradle([compile_task], self.cfg.compile_timeout)
            if passed:
                self.ui.say("[dim]Compile: passed[/dim]")
                break

            errors, all_pre = parse_kotlin_errors(output, self.root, set(changed.keys()))
            if all_pre and errors:
                files_str = ", ".join(sorted(set(e["file"] for e in errors if e["file"])))
                self.ui.say(f"[yellow]Compile errors in other files: {files_str}[/yellow]")
                break

            if errors:
                # Only send errors in the test file
                test_errors = [e for e in errors if e["file"] == t_path]
                other_errors = [e for e in errors if e["file"] != t_path]
                if other_errors and not test_errors:
                    self.ui.say("[yellow]Compile errors only in files outside the test; stopping.[/yellow]")
                    break
                err_text = format_kotlin_errors(test_errors or errors, self.root)
            else:
                lines = output.splitlines()
                err_text = "\n".join(lines[-60:])

            if fix_round < self.cfg.testgen_max_fix:
                fix_rounds += 1
                self.ui.say(f"[dim]Compile error, fix round {fix_rounds}...[/dim]")
                if not self._fix_with_model(err_text, "compilation", changed, ""):
                    break
            else:
                self.ui.say(f"[red]Compile errors remain after {self.cfg.testgen_max_fix} fix rounds.[/red]")
                break
        else:
            pass  # compile passed on first try

        # Step 8: Run tests
        pkg = _package_from_file(self.root / rel)
        test_fqcn = f"{pkg}.{class_name}Test" if pkg else f"{class_name}Test"
        test_task = run_test_task(mod, modules, test_fqcn, self.cfg.android_variant)
        test_args = f'--tests "{test_fqcn}"'
        self.ui.say(f"[dim]Running: ./gradlew {test_task} {test_args}[/dim]")

        test_passed, test_output = self._gradle([test_task, "--tests", test_fqcn],
                                                self.cfg.test_timeout)

        # Parse results
        xml_path = find_junit_xml(self.root, mod_path, self.cfg.android_variant, test_fqcn)
        test_results = []  # type: List[Dict]
        if xml_path:
            test_results = parse_junit_xml(xml_path)

        total_tests = len(test_results)
        passed_count = sum(1 for r in test_results if r["passed"])
        ignored_count = 0
        suspected_bugs = []  # type: List[str]

        # Handle test failures
        if not test_passed and test_results:
            failures = [r for r in test_results if not r["passed"]]
            if failures:
                failure_text = "\n".join(
                    f"FAILED: {f['name']}\n{f['failure_message']}\n{relative_paths(f['failure_trace'], self.root)[:500]}"
                    for f in failures
                )
                feedback = (
                    f"These tests failed:\n\n{failure_text}\n\n"
                    "Start your reply with one line per failing test:\n"
                    "<test name>: TEST_BUG or <test name>: CODE_BUG - <reason>\n"
                    "TEST_BUG: fix the test.\n"
                    "CODE_BUG: the production code is wrong. Do NOT change the assertion; "
                    'add // SUSPECTED BUG: <reason> and @Ignore("Suspected bug: <reason>").'
                )
                for remaining_fix in range(max(self.cfg.testgen_max_fix - fix_rounds, 1)):
                    self.ui.say(f"[dim]Test failures, asking model to fix...[/dim]")
                    if not self._fix_with_model(feedback, "tests", changed, ""):
                        break
                    # Re-run tests
                    test_passed, test_output = self._gradle([test_task, "--tests", test_fqcn],
                                                            self.cfg.test_timeout)
                    if test_passed:
                        if xml_path and xml_path.is_file():
                            test_results = parse_junit_xml(xml_path)
                        break

            # Count ignored (CODE_BUG)
            if (self.root / t_path).is_file():
                test_text = (self.root / t_path).read_text(encoding="utf-8", errors="replace")
                bug_matches = re.findall(
                    r'// SUSPECTED BUG:\s*(.+)', test_text
                )
                ignored_count = len(bug_matches)
                suspected_bugs = bug_matches
                total_tests = len(test_results)
                passed_count = total_tests - ignored_count - sum(
                    1 for r in test_results if not r["passed"]
                )

        self.last_diffs = []
        for c_rel, old in changed.items():
            new = (self.root / c_rel).read_text(encoding="utf-8", errors="replace") if (self.root / c_rel).exists() else ""
            d = unified_diff(c_rel, old or "", new)
            if d:
                self.last_diffs.append(d)

        # Step 9: Report
        report = format_report(t_path, total_tests, passed_count, ignored_count,
                                suspected_bugs, fix_rounds)
        self.ui.say(f"\n[green]{report}[/green]")

        self.history.append({"role": "user", "content": f"Test generation report for {class_name}"})
        self.history.append({"role": "assistant", "content": report})

    def _plan_choice(self, target: str, method: str, plan_text: str) -> str:
        """What to do with the test plan just shown: "a" accept, "c" cancel, a
        source path to add, or changes to make to it."""
        self.ui.say(r"[cyan]\[a]ccept, \[c]ancel, add a path, or type changes[/cyan]", highlight=False)
        try:
            return read_message("[dim]plan › [/dim]").strip()
        except (EOFError, KeyboardInterrupt):
            return "c"

    def _plan_cancelled(self, target: str, method: str, plan_text: str) -> None:
        self.ui.say("[dim]Cancelled.[/dim]")

    # ---- doc (KDoc generation) -----------------------------------------------------------

    def doc_gen(self, target: str, update_mode: bool = False) -> None:
        """Generate KDoc for Kotlin and Javadoc for Java declarations."""
        from .docgen import (
            scan_declarations, filter_declarations, detect_kdoc_style,
            build_doc_messages, find_outdated_kdoc,
            verify_code_unchanged, verify_kdoc_balanced, resolve_doc_target,
            format_doc_report, reindent_kdoc_blocks, language_of, doc_name,
        )

        repo_map_files = {}  # type: Dict[str, Any]
        if self.repo_map is not None:
            self.repo_map.build()
            repo_map_files = self.repo_map.files

        # Resolve target to file(s)
        try:
            kt_files = resolve_doc_target(self.root, target, repo_map_files)
        except ValueError as e:
            self.ui.say(f"[yellow]{e}[/yellow]")
            return
        for rel in list(kt_files):
            refused = redact.check_file(self.root, rel)
            if refused:
                self.ui.say(f"[red]{refused}[/red]")
                kt_files.remove(rel)
                continue
            why = textfile.problem(self.root / rel)
            if why:
                self._refuse(rel, why)
                kt_files.remove(rel)
        if not kt_files:
            return

        if len(kt_files) > 10:
            if not (self.cfg.auto_approve or self.ui.confirm(
                    f"{len(kt_files)} source files found. Continue?", default=True)):
                return

        # Detect style from existing KDoc/Javadoc, once per language present
        module_path = ""
        if kt_files:
            parts = kt_files[0].split("/")
            if "src" in parts:
                module_path = "/".join(parts[:parts.index("src")])
        styles = {}  # type: Dict[str, Dict[str, Any]]
        for lang in dict.fromkeys(language_of(f) for f in kt_files):
            style = detect_kdoc_style(self.root, module_path, lang=lang)
            styles[lang] = style
            self.ui.say(f"[dim]{doc_name(lang)} style: "
                         f"{'tags' if style['uses_tags'] else 'prose'}, "
                         f"{style['summary_style']}, {style['max_width']} cols[/dim]")

        notes_text = ""
        if self.cfg.notes_enabled:
            _, notes_text = load_notes(self.root, self.cfg.notes_file,
                                       self.cfg.notes_chars, warn_once=False)

        total_documented = 0
        total_skipped_existing = 0
        total_skipped_override = 0
        total_updated = 0
        files_changed = 0
        all_changed = {}  # type: Dict[str, Optional[str]]
        code_verified = True

        for file_idx, rel in enumerate(kt_files):
            path = self.root / rel
            try:
                source = self._read_for_edit(path)
            except (OSError, textfile.NotEditable) as e:
                self.ui.say(f"[yellow]Cannot read {rel}: {e}[/yellow]")
                continue

            lang = language_of(rel)
            style = styles[lang]
            decls = scan_declarations(source, lang=lang)
            all_decls = list(decls)

            # Count skips
            for d in all_decls:
                if d.is_override:
                    total_skipped_override += 1
                elif d.has_kdoc and not update_mode:
                    total_skipped_existing += 1

            # Filter
            to_doc = filter_declarations(
                decls, rel,
                visibility_filter=self.cfg.doc_visibility,
                include_properties=self.cfg.doc_properties,
                update_mode=update_mode,
                lang=lang,
            )

            # In update mode, also find outdated ones
            if update_mode:
                outdated = find_outdated_kdoc(source, all_decls, style["uses_tags"], lang=lang)
                outdated_names = {d.name for d in outdated}
                to_doc = [d for d in to_doc if not d.has_kdoc or d.name in outdated_names]

            if not to_doc:
                continue

            # The batches are applied to the text here; the file is written once, at
            # the end, so a batch that is reverted never reaches the disk.
            batch_size = self.cfg.doc_per_step
            batches = [to_doc[i:i + batch_size] for i in range(0, len(to_doc), batch_size)]
            say = (f"[{file_idx + 1}/{len(kt_files)}] {rel}: "
                   f"{len(to_doc)} declaration{'s' if len(to_doc) != 1 else ''}")
            with self._step(say, f"Document {rel}", "edit", [rel]) as progress:
                working = source
                documented = updated = 0
                for batch_no, batch in enumerate(batches, 1):
                    batch_update = update_mode and all(d.has_kdoc for d in batch)
                    progress(f"Batch {batch_no}/{len(batches)}: " + ", ".join(d.name for d in batch))
                    current_source = working

                    messages = build_doc_messages(
                        rel, current_source, batch, style,
                        notes_text=notes_text, update_mode=batch_update, lang=lang,
                    )
                    text = self._call_model(messages)
                    if text is None:
                        self.ui.say(f"[yellow]No reply from the model for {rel}; "
                                     f"skipping this batch.[/yellow]")
                        continue

                    blocks, problems = parse_edit_blocks(text, default_path=rel)
                    if not blocks:
                        # Smaller models often ignore the SEARCH/REPLACE format and
                        # just return the whole file in a fenced block. Recover it as
                        # a full-file replacement; the guardrails below still verify
                        # that only comments changed, so this stays safe.
                        whole = extract_code_block(text)
                        if whole is None or not whole.strip():
                            self.ui.say(f"[yellow]The model did not return usable edits for {rel} "
                                         f"(no SEARCH/REPLACE blocks and no single code block). "
                                         f"Skipping.[/yellow]")
                            continue
                        new = whole if whole.endswith("\n") else whole + "\n"
                    else:
                        new, errors = self._doc_apply(rel, current_source, blocks)
                        for fix_round in range(self.cfg.doc_max_fix if errors else 0):
                            feedback = "\n\n".join(errors)
                            feedback += ("\n\nFix the failed SEARCH/REPLACE blocks above. Only resend "
                                         "the blocks that failed. Copy the SEARCH lines exactly.")
                            retry_msgs = messages + [
                                {"role": "assistant", "content": text},
                                {"role": "user", "content": feedback},
                            ]
                            text = self._call_model(retry_msgs)
                            if text is None:
                                break
                            blocks, _ = parse_edit_blocks(text, default_path=rel)
                            if not blocks:
                                break
                            new, errors = self._doc_apply(rel, new, blocks)
                            if not errors:
                                break
                        if errors:
                            self.ui.say(f"[yellow]{len(errors)} edit block(s) for {rel} "
                                         f"did not match the file after {self.cfg.doc_max_fix} "
                                         f"retries.[/yellow]")

                    if new == current_source:
                        self.ui.say(f"[yellow]Nothing applied for {rel} in this batch.[/yellow]")
                        continue

                    # Normalise KDoc indentation to match each declaration, then
                    # guardrail: verify only comments changed.
                    new = reindent_kdoc_blocks(new)
                    diff_line = verify_code_unchanged(current_source, new)
                    if diff_line is not None:
                        self.ui.say(f"[red]Code change detected at line {diff_line} in {rel}. "
                                     f"Reverting batch.[/red]")
                        code_verified = False
                        continue

                    # Verify KDoc balanced
                    unmatched = verify_kdoc_balanced(new)
                    if unmatched is not None:
                        self.ui.say(f"[red]Unmatched /** at line {unmatched} in {rel}. "
                                     f"Reverting batch.[/red]")
                        code_verified = False
                        continue

                    working = new
                    if batch_update:
                        updated += len(batch)
                    else:
                        documented += len(batch)

                if working != source and self._doc_write(rel, source, working, all_changed):
                    total_documented += documented
                    total_updated += updated
                    files_changed += 1
                    progress(f"Documented {documented + updated} "
                             f"declaration{'s' if documented + updated != 1 else ''}")

        if all_changed:
            self.last_diffs = []
            for rel, old in all_changed.items():
                new = (self.root / rel).read_text(encoding="utf-8", errors="replace") if (self.root / rel).exists() else ""
                d = unified_diff(rel, old or "", new)
                if d:
                    self.last_diffs.append(d)
            if self.repo_map is not None:
                self._all_files = None

        report = format_doc_report(
            total_documented, files_changed, total_skipped_existing,
            total_skipped_override, total_updated, code_verified,
        )
        self.ui.say(f"\n[green]{report}[/green]")

        self.history.append({"role": "user", "content": f"/doc {target}"})
        self.history.append({"role": "assistant", "content": report})

    def _doc_apply(self, rel: str, text: str, blocks) -> Tuple[str, List[str]]:
        """/doc: apply edit blocks for `rel` to its text. Returns (new text, errors)."""
        errors = []  # type: List[str]
        for b in blocks:
            try:
                b_rel = self._rel(b.path.strip())
            except ValueError as e:
                errors.append(f"Edit for {b.path} rejected: {e}")
                continue
            if b_rel != rel:
                errors.append(f"Edit for {b_rel} rejected: only {rel} is being documented now.")
                continue
            try:
                text = apply_edit(text, b.search, b.replace)
            except EditError as e:
                errors.append(f"SEARCH/REPLACE block for {rel} failed.\n{e}\n\nThe failed block was:\n"
                              f"<<<<<<< SEARCH\n{b.search}=======\n{b.replace}>>>>>>> REPLACE")
        return text, errors

    def _doc_write(self, rel: str, old: str, new: str, all_changed: Dict[str, Optional[str]]) -> bool:
        """/doc: write one documented file, as one step of the command's undo."""
        if rel not in self.editable and not self.cfg.auto_approve:
            if not self.ui.confirm(f"The model wants to edit {rel}, which isn't in the chat. Allow?",
                                   default=True):
                self.ui.say(f"[yellow]{rel} left unchanged.[/yellow]")
                return False
            self.add([rel])
        path = self.root / rel
        try:
            data = textfile.encode(path, new)
        except textfile.NotEditable as e:
            self._refuse(rel, str(e))
            return False
        if self._write_edit(rel, old, new, data, lambda: self._save_undo(all_changed, rel, old)):
            return False
        self.editable.setdefault(rel, None)
        return True

    # ---- commands -------------------------------------------------------------------------

    def compile(self, arg: str = "", fix: Optional[Callable[[str], None]] = None) -> None:
        """/compile: compile the modules of the files in the chat, or every module
        ("all", or no files in the chat). Offers to have the model fix errors:
        fix(errors), by default a code-mode request."""
        if self.android_info is None:
            self.ui.say("[yellow]No Android/Gradle project detected.[/yellow]")
            return
        if self.cfg.compile_enabled != "on":
            self.ui.say("[yellow]Compile check is off (AGENT_COMPILE=off).[/yellow]")
            return
        modules = self.android_info["modules"]
        files = list(self.editable) + list(self.read_only)
        if arg.strip() == "all" or not files:
            # one stand-in source file per module that has code of its own
            files = [f"{info['path']}/src/main/A.kt" for name, info in sorted(modules.items())
                     if name != ":" or len(modules) == 1]
        err = self._run_compile_check(files, None)  # asked for: every error counts
        if err and self.ui.confirm("Ask the model to fix them?", default=True):
            if fix is None:
                self.send(f"Fix these compile errors:\n\n{err}", mode="code")
            else:
                fix(err)

    def undo(self) -> None:
        if not self.undo_stack:
            self.ui.say("[dim]Nothing to undo.[/dim]")
            return
        for rel, old in self.undo_stack.pop().items():
            path = self.root / rel
            if old is None:
                path.unlink(missing_ok=True)
                self.editable.pop(rel, None)
                self.ui.say(f"[dim]Removed new file {rel}[/dim]")
            else:
                path.write_bytes(old)
                self.ui.say(f"[dim]Restored {rel}[/dim]")
        self.history.append({"role": "user", "content": "I undid your last edits; the files are back "
                             "to how they were before. Don't redo them unless I ask."})
        self.history.append({"role": "assistant", "content": "Ok."})
        self.last_diffs = []

    def show_diff(self) -> None:
        if not self.last_diffs:
            self.ui.say("[dim]No edits in the last request.[/dim]")
        for d in self.last_diffs:
            self.ui.say(Syntax(d, "diff", theme="ansi_dark"))

    def micro(self, request: str) -> None:
        """Run a request through the micro-agent loop.

        A read/explain/diagram request ("show the class diagram", "explain how X
        works") is routed to the read-only analysis pipeline, which reads the
        relevant files and writes a document without touching any source. Every
        other request goes to the edit loop (Locator/Planner/Editor/...).
        """
        if self.mode != "code":
            self.ui.say("[yellow]/micro only runs in code mode.[/yellow]")
            return
        from .micro import MicroOrchestrator, AnalysisOrchestrator, is_analysis_request
        if is_analysis_request(request):
            self.ui.say("[dim]Read-only analysis request: running the analysis "
                        "pipeline (no source files will be edited).[/dim]")
            AnalysisOrchestrator(self, ui=self._ui_given).run(request)
        else:
            MicroOrchestrator(self, ui=self._ui_given).run(request)

    def analyze(self, request: str) -> None:
        """Run the read-only analysis pipeline directly (Locator/Analyst/Writer).

        Reads the relevant files and writes a Markdown document under
        docs/analysis/; never edits source. Use this to force analysis even when
        the request does not look like a read request.
        """
        if self.mode != "code":
            self.ui.say("[yellow]/analyze only runs in code mode.[/yellow]")
            return
        from .micro import AnalysisOrchestrator
        AnalysisOrchestrator(self, ui=self._ui_given).run(request)

    def jira_plan(self, key: str) -> None:
        """Read a Jira issue and print an ordered subtask plan (read-only).

        Fetches the ticket, locates the relevant code, and runs the Planner to
        break the work into small, ordered subtasks. Never edits source, writes
        a document, or sends anything back to Jira. Needs Jira configured
        (AGENT_JIRA_URL / AGENT_JIRA_EMAIL / AGENT_JIRA_TOKEN).
        """
        if self.mode != "code":
            self.ui.say("[yellow]/jira-plan only runs in code mode.[/yellow]")
            return
        from .micro import JiraPlanOrchestrator
        JiraPlanOrchestrator(self, ui=self._ui_given).run(key)

    def run(self, command: str) -> None:
        failed = True
        try:
            with running(command, self._ui_given):
                r = subprocess.run(command, shell=True, cwd=self.root, capture_output=True,
                                   text=True, timeout=600)
            output = relative_paths((r.stdout + r.stderr).strip(), self.root)
            status = f"exit code {r.returncode}"
            failed = r.returncode != 0
        except subprocess.TimeoutExpired:
            output, status = "(timed out after 600s)", "timeout"
        self.ui.say(output[-5000:] if output else "(no output)", markup=False, highlight=False)
        self.ui.say(f"[dim]{status}[/dim]")
        if output and self.ui.confirm("Add the output to the chat?", default=failed):
            text = output if len(output) < 8000 else "...(truncated)...\n" + output[-8000:]
            redact.note_untrusted(text, "log")
            self.history.append({"role": "user", "content": f"I ran `{command}` ({status}):\n```\n{text}\n```"})
            self.history.append({"role": "assistant", "content": "Ok, I've seen the output."})
            self.ui.say("[dim]Added. Now ask, e.g. 'fix the failing test'.[/dim]")


# ---- CLI ---------------------------------------------------------------------------------

app = typer.Typer(add_completion=False)


@app.command()
def main(
    files: Optional[List[str]] = typer.Argument(None, help="Files to add to the chat."),
    read: Optional[List[str]] = typer.Option(None, "--read", "-r", help="Read-only files."),
    message: Optional[str] = typer.Option(None, "--message", help="Send one message and exit."),
    micro: Optional[str] = typer.Option(None, "--micro", help="Run one request through the micro-agent loop and exit."),
    ask: bool = typer.Option(False, "--ask", help="Start in ask mode (no edits)."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Don't ask for confirmations."),
    model: Optional[str] = typer.Option(None, "--model", "-m"),
    base_url: Optional[str] = typer.Option(None, "--base-url", "-u"),
    workdir: Path = typer.Option(Path.cwd(), "--dir", "-d"),
    init_notes: bool = typer.Option(False, "--init-notes", help="Generate AGENT.md project notes."),
    review: Optional[str] = typer.Option(None, "--review", help="Review changes and exit. Targets: staged, <branch>, <file>."),
    test_gen: Optional[str] = typer.Option(None, "--test-gen", help="Generate tests for a Kotlin class and exit."),
    doc: Optional[str] = typer.Option(None, "--doc", help="Add KDoc/Javadoc to a Kotlin or Java target (class, file, folder) and exit."),
    doc_update: bool = typer.Option(False, "--doc-update", help="Update outdated KDoc instead of adding new."),
    version: bool = VERSION_OPTION,
):
    cfg = Config(workdir=workdir.resolve(), auto_approve=yes)
    if model:
        cfg.model = model
    if base_url:
        cfg.base_url = base_url
    redact.set_reporter(redact.rich_reporter(_ui))
    redact.startup_notice(cfg)
    if init_notes:
        _do_init_notes(cfg)
        return

    start_mode = "ask" if ask else "code"
    base_cfg = dataclasses.replace(cfg)  # for /cd: Coder() changes cfg for its own folder
    coder = Coder(cfg, mode=start_mode)
    if files:
        coder.add(files)
    if read:
        coder.add(read, read_only=True)

    if review is not None:
        coder.review(review)
        return

    if test_gen is not None:
        parts = test_gen.split()
        tg_target = parts[0] if parts else ""
        tg_method = parts[1] if len(parts) > 1 else ""
        coder.test_gen(tg_target, tg_method, auto_accept=yes)
        return

    if doc is not None:
        coder.doc_gen(doc, update_mode=doc_update)
        return

    if micro is not None:
        coder.micro(micro)
        return

    if message:
        if not route_intent(cfg, coder, message, _ui):
            coder.send(message)
        return

    _ui.say(f"[bold]coder[/bold] · {cfg.model} @ {cfg.base_url} · {cfg.workdir}")
    if coder.android_info is not None:
        mods = format_detected_modules(coder.android_info["modules"])
        _ui.say(f"[dim]Android project detected (modules: {mods})[/dim]")
    if cfg.notes_enabled:
        notes_path, notes_text = load_notes(cfg.workdir, cfg.notes_file, cfg.notes_chars)
        if notes_path:
            _ui.say(f"[dim]Project notes: {notes_path.name} ({len(notes_text):,} chars)[/dim]")
    if coder.skills:
        _ui.say(f"[dim]Skills: {len(coder.skills)} loaded[/dim]")
    if coder.repo_map is not None:
        with _ui.status("[dim]indexing repo map...[/dim]"):
            total, _ = coder.repo_map.build()
        _ui.say(f"[dim]Repo map: {total} files. Type /help for commands.[/dim]")
    coder.list_files()

    def use_completer() -> None:
        try:
            from .completer import CoderCompleter
            set_completer(CoderCompleter(coder))
        except ImportError:
            pass

    use_completer()
    folders = Folders(base_cfg, coder, lambda c: Coder(c, mode=start_mode))
    _ui.say()

    while True:
        n = len(coder.editable) + len(coder.read_only)
        color = "green" if coder.mode == "code" else "blue"
        prompt = f"[bold {color}]{coder.mode}[/bold {color}][dim] {folders.label} ({n} file{'s' if n != 1 else ''})[/dim] › "
        try:
            text = read_message(prompt).strip()
        except (EOFError, KeyboardInterrupt):
            break
        if not text:
            continue
        cmd, _, arg = text.partition(" ")
        arg = arg.strip()
        args = arg.split()
        try:
            if cmd in ("/exit", "/quit"):
                break
            elif cmd == "/help":
                _ui.say(HELP, markup=False, highlight=False)
            elif cmd == "/cd":
                switched = folders.cd(arg)
                if switched:
                    coder, cfg = switched, switched.cfg
                    use_completer()
                    coder.list_files()
            elif folders.is_missing():
                pass  # everything below needs the folder
            elif cmd == "/add":
                coder.add(args)
            elif cmd == "/read":
                coder.add(args, read_only=True)
            elif cmd == "/drop":
                coder.drop(args)
            elif cmd == "/ls":
                coder.list_files()
            elif cmd == "/mode":
                if arg in ("ask", "code"):
                    coder.mode = arg
                    _ui.say(f"[dim]Mode: {arg}[/dim]")
                else:
                    _ui.say("[yellow]Use /mode ask or /mode code[/yellow]")
            elif cmd == "/ask":
                coder.send(arg, mode="ask") if arg else setattr(coder, "mode", "ask")
            elif cmd == "/code":
                coder.send(arg, mode="code") if arg else setattr(coder, "mode", "code")
            elif cmd == "/micro":
                coder.micro(arg) if arg else _ui.say("[yellow]Usage: /micro <request>[/yellow]")
            elif cmd == "/analyze":
                coder.analyze(arg) if arg else _ui.say("[yellow]Usage: /analyze <request>[/yellow]")
            elif cmd in ("/jira-plan", "/jira_plan"):
                coder.jira_plan(arg) if arg else _ui.say("[yellow]Usage: /jira-plan <ISSUE-KEY>[/yellow]")
            elif cmd == "/undo":
                coder.undo()
            elif cmd == "/diff":
                coder.show_diff()
            elif cmd == "/lint":
                lint_files = args if args else None
                errors = coder.run_lint(lint_files)
                if errors:
                    for e in errors:
                        _ui.say(f"[yellow]{e}[/yellow]")
                    if _ui.confirm("Ask the model to fix them?", default=True):
                        feedback = "\n\n".join(errors)
                        coder.send(f"Fix these lint errors:\n\n{feedback}", mode="code")
                else:
                    _ui.say("[green]Lint: passed[/green]")
            elif cmd == "/test":
                if not coder.cfg.test_cmd:
                    _ui.say("[yellow]No test command set. Set AGENT_TEST_CMD.[/yellow]")
                else:
                    _ui.say(f"[dim]Running: {coder.cfg.test_cmd}[/dim]")
                    err = coder.run_test()
                    if err:
                        truncated = truncate_output(err, coder.cfg.check_output_chars)
                        _ui.say(truncated[-3000:], markup=False, highlight=False)
                        _ui.say("[red]Tests failed.[/red]")
                        if _ui.confirm("Ask the model to fix them?", default=True):
                            coder.send(f"Fix these test failures:\n\n{truncated}", mode="code")
                    else:
                        _ui.say("[green]Tests passed.[/green]")
            elif cmd == "/autotest":
                if arg in ("on", "1"):
                    coder.cfg.auto_test = True
                    _ui.say("[dim]Auto-test: on[/dim]")
                elif arg in ("off", "0"):
                    coder.cfg.auto_test = False
                    _ui.say("[dim]Auto-test: off[/dim]")
                else:
                    state = "on" if coder.cfg.auto_test else "off"
                    _ui.say(f"[dim]Auto-test: {state}. Usage: /autotest on|off[/dim]")
            elif cmd == "/compile":
                coder.compile(arg)
            elif cmd == "/modules":
                if coder.android_info is None:
                    _ui.say("[dim]No Android/Gradle project detected.[/dim]")
                else:
                    modules = coder.android_info["modules"]
                    _ui.say("[dim]Detected modules:[/dim]")
                    for mod_name in sorted(modules):
                        info = modules[mod_name]
                        kind = "Android" if info["android"] else "Kotlin/JVM"
                        _ui.say(f"  {module_display_name(mod_name)} ({info['path']}) [{kind}]")
                    in_chat = list(coder.editable) + list(coder.read_only)
                    if in_chat:
                        _ui.say("[dim]File → module mapping:[/dim]")
                        for f in in_chat:
                            mod = map_file_to_module(f, modules)
                            mod_disp = module_display_name(mod) if mod else "(none)"
                            _ui.say(f"  {f} → {mod_disp}")
            elif cmd == "/test-gen":
                parts = arg.split()
                tg_target = parts[0] if parts else ""
                tg_method = parts[1] if len(parts) > 1 else ""
                if not tg_target:
                    _ui.say("[yellow]Usage: /test-gen <class|file> \\[method][/yellow]")
                else:
                    coder.test_gen(tg_target, tg_method)
            elif cmd == "/doc":
                if not arg:
                    _ui.say("[yellow]Usage: /doc <class|file|folder> [--update][/yellow]")
                else:
                    doc_update = "--update" in arg
                    doc_target = arg.replace("--update", "").strip()
                    if doc_target:
                        coder.doc_gen(doc_target, update_mode=doc_update)
                    else:
                        _ui.say("[yellow]Usage: /doc <class|file|folder> [--update][/yellow]")
            elif cmd == "/review":
                coder.review(arg)
            elif cmd == "/debt":
                from .debt import find_shortcuts, format_debt
                _ui.say(format_debt(find_shortcuts(coder.root)), markup=False, highlight=False)
            elif cmd == "/skills":
                _ui.say(list_skills_display(coder.skills))
            elif cmd == "/skill":
                if not arg or arg == "off":
                    coder._pinned_skill = None
                    _ui.say("[dim]Skill unpinned.[/dim]")
                else:
                    match = [s for s in coder.skills if s.name == arg]
                    if match:
                        coder._pinned_skill = match[0]
                        _ui.say(f"[dim]Skill pinned: {match[0].name}[/dim]")
                    else:
                        _ui.say(f"[yellow]No skill named '{arg}'. Use /skills to list.[/yellow]")
            elif cmd == "/notes":
                if cfg.notes_enabled:
                    notes_path, notes_text = load_notes(cfg.workdir, cfg.notes_file, cfg.notes_chars, warn_once=False)
                    if notes_path:
                        _ui.say(f"[dim]Notes file: {notes_path}[/dim]")
                        _ui.say(notes_text, markup=False, highlight=False)
                    else:
                        _ui.say("[dim]No project notes file found. Create one with:\n"
                                "  coder --init-notes\n"
                                "Or create AGENT.md in the project root.[/dim]")
                else:
                    _ui.say("[dim]Project notes disabled (AGENT_NOTES=0).[/dim]")
            elif cmd == "/run":
                coder.run(arg) if arg else _ui.say("[yellow]Usage: /run <command>[/yellow]")
            elif cmd == "/map":
                if coder.repo_map is None:
                    _ui.say("[dim]Repo map is off (AGENT_MAP=0).[/dim]")
                else:
                    coder.repo_map.build()
                    _ui.say(coder.repo_map.render(query=arg, budget=cfg.map_chars),
                            markup=False, highlight=False)
            elif cmd == "/tokens":
                coder.token_report()
            elif cmd == "/clear":
                coder.history.clear()
                _ui.say("[dim]History cleared.[/dim]")
            elif cmd == "/reset":
                coder.history.clear()
                coder.drop([])
            elif cmd == "/check":
                _ui.say(", ".join(list_models(cfg)))
            elif cmd == "/model":
                switch_model(cfg, arg, _ui)
            elif text.startswith("/"):
                _ui.say(f"[yellow]Unknown command {cmd}. Type /help.[/yellow]")
            elif not route_intent(cfg, coder, text, _ui):
                coder.send(text)
        except KeyboardInterrupt:
            _ui.say("\n[yellow]Interrupted.[/yellow]")
        _ui.say()


def _do_init_notes(cfg: Config) -> None:
    """Generate AGENT.md by asking the model about the project."""
    if notes_exist(cfg.workdir, cfg.notes_file):
        _ui.say("[yellow]A project notes file already exists. "
                "Edit it directly or delete it first.[/yellow]")
        return

    from .repomap import RepoMap
    rm = RepoMap(cfg.workdir)
    with _ui.status("[dim]indexing repo...[/dim]"):
        rm.build()
    map_text = rm.render(budget=cfg.map_chars)
    info = gather_init_info(cfg.workdir, map_text)
    prompt = INIT_PROMPT.format(info=info)

    _ui.say("[dim]Asking the model to draft project notes...[/dim]")
    from .llm import chat as llm_chat, LLMError
    messages = [
        {"role": "system", "content": "You are a helpful assistant. Write concise, accurate project documentation."},
        {"role": "user", "content": prompt},
    ]
    try:
        with _ui.status("[dim]waiting for model...[/dim]"):
            reply = llm_chat(cfg, messages)
    except LLMError as e:
        _ui.say(f"[red]{e}[/red]")
        return

    draft = reply.content.strip()
    _ui.say("\n" + draft + "\n")

    if not _ui.confirm("Save as AGENT.md?", default=True):
        _ui.say("[dim]Not saved.[/dim]")
        return

    out = cfg.workdir / "AGENT.md"
    out.write_text(draft + "\n", encoding="utf-8")
    _ui.say(f"[green]Saved {out}[/green]")
    _ui.say("[dim]Review and edit it — the model drafted it from your code, "
            "so check that it's accurate.[/dim]")


if __name__ == "__main__":
    app()
