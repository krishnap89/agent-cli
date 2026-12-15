"""Automatic checks after edits: built-in lint (syntax) and custom lint/test commands.

Used by coder after applying edits to catch errors before the user sees broken code.
"""
import json
import os
import re
import shlex
import subprocess
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .busy import running


def relative_paths(text: str, root: Path) -> str:
    """Shorten full paths in text meant for the model: project -> ., home -> ~."""
    for base, short in ((root.resolve(), "."), (Path.home(), "~")):
        if len(base.parts) > 2:  # a root like /app would also match inside src/app
            text = re.sub(rf"(?:file://)?{re.escape(str(base))}(?![\w-])", short, text)
    return text


def builtin_lint(root: Path, files: List[str]) -> List[str]:
    """Run built-in syntax checks on changed files. Returns a list of error strings."""
    errors = []
    for rel in files:
        path = root / rel
        if not path.exists():
            continue
        ext = path.suffix.lower()
        if ext == ".py":
            err = _check_python(path, rel)
            if err:
                errors.append(err)
        elif ext == ".json":
            err = _check_json(path, rel)
            if err:
                errors.append(err)
        elif ext == ".xml":
            err = _check_xml(path, rel)
            if err:
                errors.append(err)
    return errors


def _check_python(path: Path, rel: str) -> Optional[str]:
    try:
        source = path.read_text(encoding="utf-8", errors="replace")
        compile(source, rel, "exec")
        return None
    except SyntaxError as e:
        lines = source.splitlines()
        lineno = e.lineno or 1
        start = max(lineno - 3, 0)
        end = min(lineno + 2, len(lines))
        context_lines = []
        for i in range(start, end):
            marker = " >> " if i + 1 == lineno else "    "
            context_lines.append(f"{marker}{i + 1:>4} {lines[i]}")
        context = "\n".join(context_lines)
        return f"{rel} line {lineno}: SyntaxError: {e.msg}\n{context}"


def _check_json(path: Path, rel: str) -> Optional[str]:
    try:
        json.loads(path.read_text(encoding="utf-8", errors="replace"))
        return None
    except json.JSONDecodeError as e:
        return f"{rel} line {e.lineno} col {e.colno}: JSONDecodeError: {e.msg}"


def _check_xml(path: Path, rel: str) -> Optional[str]:
    try:
        ET.parse(str(path))
        return None
    except ET.ParseError as e:
        line, col = e.position if hasattr(e, "position") else (1, 0)
        return f"{rel} line {line} col {col}: XMLParseError: {e}"


def ext_lint_cmd(ext: str) -> Optional[str]:
    """Look up AGENT_LINT_CMD_<EXT> env var. ext should be like '.kt'."""
    key = "AGENT_LINT_CMD_" + ext.lstrip(".").upper()
    return os.environ.get(key, "") or None


def custom_lint(root: Path, files: List[str], cmd: str, timeout: int = 60, ui=None) -> Optional[str]:
    """Run a custom lint command. Returns error output on failure, None on success."""
    quoted = " ".join(shlex.quote(f) for f in files)
    full_cmd = cmd.replace("{files}", quoted)
    try:
        with running(full_cmd, ui):
            r = subprocess.run(
                full_cmd, shell=True, cwd=root,
                capture_output=True, text=True, timeout=timeout,
            )
    except subprocess.TimeoutExpired:
        return f"Lint command timed out after {timeout}s: {full_cmd}"
    if r.returncode != 0:
        return relative_paths((r.stdout + r.stderr).strip(), root)
    return None


def run_tests(root: Path, cmd: str, timeout: int = 600, ui=None) -> Tuple[bool, str]:
    """Run the test command. Returns (passed, output)."""
    try:
        with running(cmd, ui):
            r = subprocess.run(
                cmd, shell=True, cwd=root,
                capture_output=True, text=True, timeout=timeout,
            )
    except subprocess.TimeoutExpired:
        return False, f"Test command timed out after {timeout}s: {cmd}"
    output = relative_paths((r.stdout + r.stderr).strip(), root)
    return r.returncode == 0, output


def truncate_output(text: str, max_chars: int) -> str:
    """Keep the END of the output (where errors/tracebacks are), truncating the start."""
    if len(text) <= max_chars:
        return text
    return "...(truncated)...\n" + text[-max_chars:]
