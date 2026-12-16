"""Run a process for the ACP client: output streamed into the running tool
call, killed with everything it started on session/cancel.

Used for agent mode's run_command and for the Gradle runs of /compile and
/test-gen.
"""
import codecs
import os
import signal
import subprocess
import threading
import time
from pathlib import Path
from typing import List, Tuple, Union

from .ui import AcpUI, TurnCancelled

OUTPUT_EVERY = 0.25  # seconds between streamed output updates


def run_streaming(command: Union[str, List[str]], cwd: Path, timeout: float,
                  session, ui: AcpUI) -> Tuple[int, str, str]:
    """Run `command` (a shell line, or argv) and return (exit code, stdout, stderr).

    Its output goes to ui.tool_output() as it arrives. session.cancelled() is
    polled: on cancel the process group is killed, the tool call is closed as
    cancelled and TurnCancelled is raised. Raises subprocess.TimeoutExpired
    after `timeout` seconds, the process killed."""
    proc = subprocess.Popen(command, shell=isinstance(command, str), cwd=cwd,
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, start_new_session=True)
    out: List[str] = []
    err: List[str] = []
    both: List[str] = []  # in arrival order, for the client
    lock = threading.Lock()

    def pump(stream, into: List[str]) -> None:
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        fd = stream.fileno()
        while True:
            try:
                data = os.read(fd, 65536)
            except OSError:  # closed under us: the command is over
                return
            text = decoder.decode(data, final=not data)
            if text:
                with lock:
                    into.append(text)
                    both.append(text)
            if not data:
                return

    readers = [threading.Thread(target=pump, args=(proc.stdout, out), daemon=True),
               threading.Thread(target=pump, args=(proc.stderr, err), daemon=True)]
    for r in readers:
        r.start()
    deadline = time.monotonic() + timeout
    shown, last = 0, 0.0
    try:
        while True:
            if session.cancelled():
                kill(proc)
                with lock:
                    so_far = "".join(both)
                ui.tool_cancelled(so_far)
                raise TurnCancelled()
            if time.monotonic() > deadline:
                kill(proc)
                raise subprocess.TimeoutExpired(command, timeout)
            if proc.poll() is not None:
                for r in readers:  # a background child may keep the pipes open
                    r.join(timeout=1)
                break
            now = time.monotonic()
            with lock:
                count, text = len(both), "".join(both)
            if count != shown and now - last >= OUTPUT_EVERY:
                ui.tool_output(text)
                shown, last = count, now
            time.sleep(0.05)
    finally:
        for stream in (proc.stdout, proc.stderr):
            try:
                stream.close()
            except OSError:
                pass
    with lock:
        return proc.returncode, "".join(out), "".join(err)


def kill(proc: subprocess.Popen) -> None:
    """Stop the process and everything it started (its own process group)."""
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError, AttributeError):
        proc.terminate()
    try:
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, AttributeError):
            proc.kill()
        proc.wait()
