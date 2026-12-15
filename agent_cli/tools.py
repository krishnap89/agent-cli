import difflib
import subprocess
from pathlib import Path
from typing import Optional

from rich.console import Console
from rich.prompt import Confirm
from rich.text import Text

from . import redact
from .busy import running
from .checks import relative_paths
from .config import Config
from .repomap import RepoMap
from .term import reveal
from .ui import UI, TerminalUI

console = Console()

# ---- JSON schemas sent to the model ----------------------------------------

TOOL_SCHEMAS = [
    {
        "name": "list_dir",
        "description": "List files and folders at a path (relative to the working directory).",
        "input_schema": {
            "type": "object",
            "properties": {"path": {"type": "string", "default": "."}},
        },
    },
    {
        "name": "repo_map",
        "description": "Ranked outline of the codebase (files, classes, functions, line numbers). "
                       "Give a query like 'tax calculation' to focus on matching code, and/or a "
                       "path to limit it to a folder.",
        "input_schema": {
            "type": "object",
            "properties": {"query": {"type": "string"}, "path": {"type": "string"}},
        },
    },
    {
        "name": "outline",
        "description": "List all classes and functions in one file with line numbers. "
                       "Use it before read_file on large files.",
        "input_schema": {
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
        },
    },
    {
        "name": "read_file",
        "description": "Read a text file with line numbers. For large files pass start_line and "
                       "end_line to read only the part you need (max 400 lines per call).",
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "start_line": {"type": "integer"},
                "end_line": {"type": "integer"},
            },
            "required": ["path"],
        },
    },
    {
        "name": "write_file",
        "description": "Create or overwrite a file with the given content.",
        "input_schema": {
            "type": "object",
            "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
            "required": ["path", "content"],
        },
    },
    {
        "name": "edit_file",
        "description": "Replace an exact, unique string in a file with a new string.",
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "old_str": {"type": "string"},
                "new_str": {"type": "string"},
            },
            "required": ["path", "old_str", "new_str"],
        },
    },
    {
        "name": "search",
        "description": "Find where a class, function or text appears in the code, and also files "
                       "whose name matches the pattern (so 'agent.py' finds the file even if no code "
                       "mentions it). Plain text by default (e.g. 'LoginViewModel' or 'fun login('); "
                       "set regex=true for a regex (filename matching is skipped in regex mode). "
                       "Optional path limits it to a folder. Skips build output.",
        "input_schema": {
            "type": "object",
            "properties": {
                "pattern": {"type": "string"},
                "path": {"type": "string", "default": "."},
                "regex": {"type": "boolean"},
            },
            "required": ["pattern"],
        },
    },
    {
        "name": "dependency_graph",
        "description": "Show what a file depends on and what depends on it. "
                       "Returns incoming and outgoing file dependencies with the shared symbols.",
        "input_schema": {
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
        },
    },
    {
        "name": "apply_patch",
        "description": "Apply several edits across one or more files in a single atomic step: "
                       "every edit is checked first, and nothing is written unless all of them "
                       "match. Each edit replaces an exact, unique string (old_str) in a file with "
                       "new_str; set old_str to \"\" to create a new file from new_str. Prefer this "
                       "over repeated edit_file calls when a change touches multiple places.",
        "input_schema": {
            "type": "object",
            "properties": {
                "edits": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string"},
                            "old_str": {"type": "string"},
                            "new_str": {"type": "string"},
                        },
                        "required": ["path", "new_str"],
                    },
                },
            },
            "required": ["edits"],
        },
    },
    {
        "name": "todo",
        "description": "Track a multi-step task as a checklist that persists across turns. "
                       "action='set' replaces the whole list from items (each {text, status} with "
                       "status one of pending|in_progress|done); action='list' shows the current "
                       "list. Keep exactly one item in_progress. Use it to plan and show progress "
                       "on tasks with several steps.",
        "input_schema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["set", "list"]},
                "items": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "text": {"type": "string"},
                            "status": {"type": "string",
                                       "enum": ["pending", "in_progress", "done"]},
                        },
                        "required": ["text"],
                    },
                },
            },
            "required": ["action"],
        },
    },
    {
        "name": "run_command",
        "description": "Run a shell command in the working directory. Returns stdout/stderr.",
        "input_schema": {
            "type": "object",
            "properties": {"command": {"type": "string"}},
            "required": ["command"],
        },
    },
]

# Jira tools are read-only and only offered when Jira is configured (see
# Tools.schemas and Config.jira_*). Kept separate so render_tool_docs can skip
# them when there are no credentials.
JIRA_TOOL_SCHEMAS = [
    {
        "name": "jira_issue",
        "description": "Read one Jira issue by key (e.g. PROJ-123): summary, status, "
                       "assignee, description and comments. Use it to pull the ticket "
                       "before implementing or explaining work.",
        "input_schema": {
            "type": "object",
            "properties": {"key": {"type": "string"}},
            "required": ["key"],
        },
    },
    {
        "name": "jira_search",
        "description": "Search Jira issues with a JQL query, e.g. "
                       "'project = PROJ AND status = \"In Progress\"'. Returns a compact "
                       "list of key, status, type, summary and assignee.",
        "input_schema": {
            "type": "object",
            "properties": {
                "jql": {"type": "string"},
                "max_results": {"type": "integer", "default": 20},
            },
            "required": ["jql"],
        },
    },
]

# What each tool does, for the UI: ACP-style kinds (read, edit, search, execute,
# think, fetch, other). Unknown names are "other".
TOOL_KINDS = {
    "list_dir": "read", "repo_map": "read", "outline": "read", "read_file": "read",
    "dependency_graph": "read", "search": "search", "jira_search": "search",
    "write_file": "edit", "edit_file": "edit", "apply_patch": "edit",
    "run_command": "execute", "todo": "think", "jira_issue": "fetch",
}

MAX_OUTPUT = 8_000  # chars returned to the model per tool call
SEARCH_MAX_LINES = 40  # matching lines returned by search
SEARCH_PER_FILE = 5    # matching lines per file
SEARCH_SKIP_DIRS = {".git", "build", ".gradle", ".idea", ".cxx", ".kotlin", "node_modules",
                    "__pycache__", ".venv", "venv", ".agent-cache", "captures", "out", "dist"}


# ---- Implementations --------------------------------------------------------

class ToolError(Exception):
    pass


class Tools:
    def __init__(self, cfg: Config, ui: Optional[UI] = None):
        self.cfg = cfg
        # Without a UI of its own it prints with this module's console, as before
        self.ui = ui or TerminalUI(lambda: console, lambda: Confirm)
        self.root = cfg.workdir.resolve()
        self.repo_map = RepoMap(self.root)
        self._map_built = False
        self.todos: list[dict] = []  # session task list: {text, status}
        # Files the last call changed: [{"path", "old_text" (None = new), "new_text"}]
        self.last_diffs: list[dict] = []

    _DIFF_MAX_LINES = 60  # lines of a diff shown before a write is confirmed
    # Approvals bigger than this can scroll their start off screen, so Enter means no
    _ENTER_YES_MAX_CHARS = 500
    _ENTER_YES_MAX_LINES = 10

    def ensure_map(self) -> RepoMap:
        """Build (or refresh from cache) the repo map; cheap after the first time."""
        with self.ui.status("[dim]indexing codebase for repo map...[/dim]"):
            self.repo_map.build()
        self._map_built = True
        return self.repo_map

    def _resolve(self, path: str) -> Path:
        p = (self.root / path).resolve()
        if not p.is_relative_to(self.root):
            raise ToolError(f"Path escapes working directory: {path}")
        return p

    def _resolve_sendable(self, path: str) -> Path:
        """Like _resolve, but refuse files that must never reach the model
        (keystores, private keys, .agentignore) and warn once for .env & co."""
        p = self._resolve(path)
        refused = redact.check_file(self.root, p)
        if refused:
            raise ToolError(refused)
        return p

    def _confirm(self, action: str, preview_plain: bool = True) -> bool:
        if self.cfg.auto_approve:
            return True
        shown = reveal(action)
        # Enter means yes only when all of the action is plainly visible.
        plain = (preview_plain and shown == action and len(shown.expandtabs()) <= self._ENTER_YES_MAX_CHARS
                 and shown.count("\n") < self._ENTER_YES_MAX_LINES)
        if not plain:
            self.ui.say("[yellow]Hidden characters or a long action: read it all, "
                        "then type y to allow.[/yellow]")
        # Text, not markup: markup and :emoji: codes would change what is approved
        return self.ui.confirm(Text.assemble(("Allow:", "yellow"), " ", shown), default=plain)

    def _show_diff(self, rel: str, old_text: str, new_text: str) -> bool:
        """Print a colored, line-capped unified diff before a write is confirmed,
        so the user sees what will change instead of approving blind.

        Returns False if any added line, shown or not, has hidden characters."""
        if self.cfg.auto_approve:
            return True  # no human to show it to
        if old_text == new_text:
            self.ui.say(Text(f"{reveal(rel)}: no change", style="dim"))
            return True
        label = "new file" if old_text == "" else rel
        diff = list(difflib.unified_diff(
            self._diff_lines(old_text), self._diff_lines(new_text),
            fromfile=label, tofile=label, lineterm="", n=2,
        ))[2:]  # drop the two headers by position: content can start with ++ or -- too
        adds = dels = shown = 0
        plain = True
        body = []
        for line in diff:
            if line.startswith("+"):
                adds += 1
                plain = plain and reveal(line) == line
            elif line.startswith("-"):
                dels += 1
            if shown < self._DIFF_MAX_LINES:
                style = {"@": "cyan", "+": "green", "-": "red"}.get(line[:1], "dim")
                body.append(Text(reveal(line), style=style))  # file content is not markup
                shown += 1
        self.ui.say(Text.assemble((f"~ {reveal(rel)}", "yellow"), " ",
                                  (f"(+{adds} -{dels})", "dim")))
        self.ui.say(Text("\n").join(body))
        if shown >= self._DIFF_MAX_LINES:
            self.ui.say(f"[dim]... diff truncated ({self._DIFF_MAX_LINES} lines shown)[/dim]")
        return plain

    def _diff_entry(self, p: Path, old_text: Optional[str], new_text: str) -> dict:
        return {"path": p.relative_to(self.root).as_posix(), "old_text": old_text, "new_text": new_text}

    @staticmethod
    def _diff_lines(text: str) -> list:
        # Not splitlines(): it swallows \\r, \\f and U+2028, which must be shown.
        lines = text.replace("\r\n", "\n").split("\n")
        return lines[:-1] if lines[-1] == "" else lines

    # ---- file and shell access: a front end (ACP) can route these elsewhere ----

    def _read(self, p: Path, errors: str = "strict") -> str:
        """A file's text as the tools see it."""
        return p.read_text(encoding="utf-8", errors=errors)

    def _write(self, p: Path, text: str) -> None:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")

    def _shell(self, command: str) -> subprocess.CompletedProcess:
        """Run an approved command. Raises subprocess.TimeoutExpired after 120 s."""
        with running(command, self.ui):
            return subprocess.run(command, shell=True, cwd=self.root,
                                  capture_output=True, text=True, timeout=120)

    def run(self, name: str, args: dict) -> str:
        fn = getattr(self, f"t_{name}", None)
        if fn is None:
            noun = "action" if self.cfg.tool_format == "action" else "tool"
            raise ToolError(f"Unknown {noun}: {name}")
        self.last_diffs = []
        out = fn(**args)
        if len(out) > MAX_OUTPUT:
            out = out[:MAX_OUTPUT] + f"\n... [truncated {len(out) - MAX_OUTPUT} chars]"
        return out

    def t_list_dir(self, path: str = ".") -> str:
        p = self._resolve(path)
        skip = {".git", "node_modules", "__pycache__", ".venv", "venv"}
        entries = sorted(e for e in p.iterdir() if e.name not in skip)
        return "\n".join(f"{e.name}/" if e.is_dir() else e.name for e in entries) or "(empty)"

    def t_read_file(self, path: str, start_line: int = None, end_line: int = None) -> str:
        lines = self._read(self._resolve_sendable(path), errors="replace").splitlines()
        total = len(lines)
        max_lines = 400
        start = max(int(start_line or 1), 1)
        end = min(int(end_line or start + max_lines - 1), total, start + max_lines - 1)
        out, size = [], 0
        for i in range(start, end + 1):
            row = f"{i:>5} {lines[i - 1]}"
            if size + len(row) > MAX_OUTPUT - 300 and out:
                end = i - 1  # stop at a line boundary, keep room for the hint
                break
            out.append(row)
            size += len(row) + 1
        body = "\n".join(out)
        if start > 1 or end < total:
            body = f"[{path}: lines {start}-{end} of {total}]\n" + body
            if end < total:
                body += f"\n[... {total - end} more lines; use start_line={end + 1} to continue]"
        return body or "(empty file)"

    def t_repo_map(self, query: str = "", path: str = "") -> str:
        return self.ensure_map().render(query=query, budget=self.cfg.map_chars, focus=path)

    def t_outline(self, path: str) -> str:
        rel = self._resolve(path).relative_to(self.root).as_posix()
        return self.ensure_map().outline(rel)

    def t_write_file(self, path: str, content: str) -> str:
        p = self._resolve_sendable(path)
        existed = p.exists()
        old = self._read(p, errors="replace") if existed else ""
        plain = self._show_diff(path, old, content)
        if not self._confirm(f"write {path} ({len(content)} chars)", plain):
            return "User denied the write."
        self._write(p, content)
        self.last_diffs = [self._diff_entry(p, old if existed else None, content)]
        return f"Wrote {path}"

    def t_edit_file(self, path: str, old_str: str, new_str: str) -> str:
        p = self._resolve_sendable(path)
        text = self._read(p)
        count = text.count(old_str)
        if count != 1:
            raise ToolError(f"old_str found {count} times in {path}; it must be unique.")
        plain = self._show_diff(path, text, text.replace(old_str, new_str))
        if not self._confirm(f"edit {path}", plain):
            return "User denied the edit."
        self._write(p, text.replace(old_str, new_str))
        self.last_diffs = [self._diff_entry(p, text, text.replace(old_str, new_str))]
        return f"Edited {path}"

    def t_apply_patch(self, edits: list) -> str:
        if not isinstance(edits, list) or not edits:
            raise ToolError("apply_patch needs a non-empty 'edits' list.")
        # Phase 1: validate every edit against the current (in-memory) file state.
        # Later edits to the same file see earlier ones, so a sequence of edits to
        # one file is checked as it will actually apply.
        pending: dict[Path, str] = {}   # resolved path -> new full text
        originals: dict[Path, str] = {}  # resolved path -> on-disk text (for the diff summary)
        plan = []  # (rel_path, is_new) per edit, for the confirm prompt / summary
        for i, e in enumerate(edits):
            if not isinstance(e, dict):
                raise ToolError(f"edit #{i + 1} is not an object.")
            path, new_str = e.get("path"), e.get("new_str")
            old_str = e.get("old_str", "")
            if not path or new_str is None:
                raise ToolError(f"edit #{i + 1} needs 'path' and 'new_str'.")
            p = self._resolve_sendable(path)
            if p not in pending:
                if p.exists():
                    originals[p] = pending[p] = self._read(p)
                else:
                    originals[p] = None
                    pending[p] = None  # not yet created
            is_new = old_str == ""
            if is_new:
                if pending[p] is not None:
                    raise ToolError(f"edit #{i + 1}: {path} already exists; "
                                    "pass the text to replace in old_str instead of \"\".")
                pending[p] = new_str
            else:
                if pending[p] is None:
                    raise ToolError(f"edit #{i + 1}: {path} does not exist.")
                count = pending[p].count(old_str)
                if count != 1:
                    raise ToolError(f"edit #{i + 1}: old_str found {count} times in {path}; "
                                    "it must match exactly once (include surrounding lines "
                                    "to make it unique).")
                pending[p] = pending[p].replace(old_str, new_str)
            plan.append((p.relative_to(self.root).as_posix(), is_new))

        files = {rel for rel, _ in plan}
        summary = ", ".join(sorted(files))
        plain = True
        for p, text in pending.items():
            plain = self._show_diff(p.relative_to(self.root).as_posix(),
                                    originals[p] or "", text) and plain
        if not self._confirm(f"apply {len(edits)} edit(s) to {len(files)} file(s): {summary}", plain):
            return "User denied the patch."
        # Phase 2: all edits validated — write.
        for p, text in pending.items():
            self._write(p, text)
        self.last_diffs = [self._diff_entry(p, originals[p], text) for p, text in pending.items()]
        created = sorted(rel for rel, is_new in plan if is_new)
        changed = sorted(f for f in files if f not in created)
        parts = [f"Applied {len(edits)} edit(s)."]
        if changed:
            parts.append("Changed: " + ", ".join(changed))
        if created:
            parts.append("Created: " + ", ".join(created))
        return " ".join(parts)

    def t_dependency_graph(self, path: str) -> str:
        rel = self._resolve(path).relative_to(self.root).as_posix()
        return self.ensure_map().deps(rel)

    def _find_files(self, pattern: str, rel: str) -> list:
        """Paths whose name/path contains `pattern` (case-insensitive).

        Content search greps file *contents*, so a query that is really a
        filename ('agent.py') finds nothing useful. Matching paths too means
        'where is X.py' works whether X.py is referenced in code or not.
        """
        in_git = subprocess.run(["git", "rev-parse", "--is-inside-work-tree"], cwd=self.root,
                                capture_output=True, text=True).returncode == 0
        if in_git:
            r = subprocess.run(["git", "ls-files", "--cached", "--others",
                                "--exclude-standard", "--", rel],
                               cwd=self.root, capture_output=True, text=True, timeout=30)
            paths = r.stdout.splitlines()
        else:
            base = self._resolve(rel)
            paths = [p.relative_to(self.root).as_posix() for p in base.rglob("*")
                     if p.is_file() and not any(part in SEARCH_SKIP_DIRS
                                                for part in p.relative_to(self.root).parts)]
        needle = pattern.lower()
        return [p for p in paths if needle in p.lower()][:SEARCH_MAX_LINES]

    def t_search(self, pattern: str, path: str = ".", regex=False) -> str:
        if isinstance(regex, str):  # small models sometimes send "true"
            regex = regex.strip().lower() in ("true", "1", "yes")
        target = self._resolve(path)
        rel = target.relative_to(self.root).as_posix() or "."
        mode = "-E" if regex else "-F"  # plain text by default: "foo(" must not be a regex error
        in_git = subprocess.run(["git", "rev-parse", "--is-inside-work-tree"], cwd=self.root,
                                capture_output=True, text=True).returncode == 0
        if in_git:  # respects .gitignore (build/ etc.), includes untracked files
            cmd = ["git", "grep", "-n", "-I", "--untracked", mode, "-e", pattern, "--", rel]
        else:
            cmd = ["grep", "-rnI", mode] + [f"--exclude-dir={d}" for d in SEARCH_SKIP_DIRS] \
                  + ["-e", pattern, rel]
        try:
            r = subprocess.run(cmd, cwd=self.root, capture_output=True, text=True, timeout=60)
        except subprocess.TimeoutExpired:
            return "Search timed out. Narrow it with path (e.g. a module folder)."
        if r.returncode > 1:  # 1 = no matches; 2 (grep) / 128 (git grep) = error
            hint = " Set regex=false to search for plain text." if regex else ""
            return f"Search error: {relative_paths(r.stderr.strip(), self.root)[:300]}.{hint}"

        hits = []
        red = redact.get(self.root)
        blocked = {}  # file -> bool, so each file's policy is computed once
        for line in r.stdout.splitlines():
            if line.startswith("./"):
                line = line[2:]
            file = line.split(":", 1)[0]
            if any(part in SEARCH_SKIP_DIRS for part in file.split("/")):
                continue
            if file not in blocked:
                blocked[file] = red.file_policy(file).action == "block"
            if not blocked[file]:
                hits.append(line)
        file_matches = [] if regex else self._find_files(pattern, rel)
        if not hits:
            where = "the project" if rel == "." else rel
            if file_matches:
                listed = "\n".join(f"  {f}" for f in file_matches)
                return (f"No file *contents* match {pattern!r}, but it looks like a filename. "
                        f"{len(file_matches)} file(s) have it in their path:\n{listed}")
            return (f"No matches for {pattern!r} in {where}. Try a shorter name, another spelling, "
                    "or repo_map(query).")

        by_file = {}
        for line in hits:
            by_file.setdefault(line.split(":", 1)[0], []).append(line)
        out, shown = [], 0
        for file, lines in by_file.items():
            if shown >= SEARCH_MAX_LINES:
                break
            out.append(file)
            for line in lines[:SEARCH_PER_FILE]:
                _, num, text = (line.split(":", 2) + ["", ""])[:3]
                out.append(f"  {num}: {text.strip()[:160]}")
                shown += 1
            if len(lines) > SEARCH_PER_FILE:
                out.append(f"  ... {len(lines) - SEARCH_PER_FILE} more in this file")
        header = f"{len(hits)} matches in {len(by_file)} files"
        if shown < len(hits):
            header += f" (showing {shown}; narrow with path or a more specific pattern)"
        result = header + "\n" + "\n".join(out)
        extra = [f for f in file_matches if f not in by_file]
        if extra:
            result += ("\n\nFiles whose name also matches:\n"
                       + "\n".join(f"  {f}" for f in extra))
        return result

    _TODO_STATUSES = {"pending", "in_progress", "done"}

    def _render_todos(self) -> str:
        if not self.todos:
            return "(todo list is empty)"
        marks = {"pending": "[ ]", "in_progress": "[~]", "done": "[x]"}
        done = sum(1 for t in self.todos if t["status"] == "done")
        lines = [f"Tasks ({done}/{len(self.todos)} done):"]
        lines += [f"  {marks[t['status']]} {t['text']}" for t in self.todos]
        return "\n".join(lines)

    def t_todo(self, action: str, items: list = None) -> str:
        if action == "list":
            return self._render_todos()
        if action != "set":
            raise ToolError("todo action must be 'set' or 'list'.")
        if not isinstance(items, list):
            raise ToolError("todo action='set' needs an 'items' list.")
        new = []
        for i, it in enumerate(items):
            if not isinstance(it, dict) or not it.get("text"):
                raise ToolError(f"todo item #{i + 1} needs a 'text' field.")
            status = it.get("status", "pending")
            if status not in self._TODO_STATUSES:
                raise ToolError(f"todo item #{i + 1} has invalid status {status!r}; "
                                "use pending, in_progress or done.")
            new.append({"text": str(it["text"]), "status": status})
        self.todos = new
        return self._render_todos()

    def t_run_command(self, command: str) -> str:
        if not isinstance(command, str):  # shlex.split(None) would wait on stdin
            raise ToolError("command must be a string.")
        refused = self._blocked_in_command(command)
        if refused:
            raise ToolError(refused + " Run the command yourself if you need it.")
        if not self._confirm(f"run `{command}`"):
            return "User denied the command."
        try:
            r = self._shell(command)
        except subprocess.TimeoutExpired:
            return "Command timed out after 120s."
        out = f"exit code: {r.returncode}\n--- stdout ---\n{r.stdout}\n--- stderr ---\n{r.stderr}"
        out = relative_paths(out, self.root)
        redact.note_untrusted(out, "log")
        return out

    def _blocked_in_command(self, command: str):
        """A refusal if the command names a blocked file (`cat release.jks`,
        `head secrets/x.key`): its output would carry the file's content."""
        import shlex
        try:
            tokens = shlex.split(command)
        except ValueError:
            tokens = command.split()
        red = redact.get(self.root)
        for tok in tokens:
            tok = tok.split("=", 1)[-1] if tok.startswith("-") else tok
            if not tok or tok.startswith("-"):
                continue
            try:
                p = (self.root / tok).resolve()
            except (OSError, ValueError):
                continue
            if p.is_file() and p.is_relative_to(self.root):
                refused = red.check_file(p)
                if refused:
                    return refused
        return None

    # ---- Jira (read-only) ---------------------------------------------------

    def t_jira_issue(self, key: str) -> str:
        from . import jira
        if not jira.is_configured(self.cfg):
            return ("Jira is not configured. Set AGENT_JIRA_URL, AGENT_JIRA_EMAIL "
                    "and AGENT_JIRA_TOKEN.")
        try:
            out = jira.get_issue(self.cfg, key)
            redact.note_untrusted(out, "jira")
            return out
        except jira.JiraError as e:
            return f"Jira error: {e}"

    def t_jira_search(self, jql: str, max_results: int = 20) -> str:
        from . import jira
        if not jira.is_configured(self.cfg):
            return ("Jira is not configured. Set AGENT_JIRA_URL, AGENT_JIRA_EMAIL "
                    "and AGENT_JIRA_TOKEN.")
        try:
            out = jira.search_issues(self.cfg, jql, max_results)
            redact.note_untrusted(out, "jira")
            return out
        except jira.JiraError as e:
            return f"Jira error: {e}"
