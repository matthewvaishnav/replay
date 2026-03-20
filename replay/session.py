"""
replay/session.py

PTY-based session recorder. Wraps an SSH session (or local shell)
and captures every command the user types, in real-time.

How it works:
  1. Forks a child process running ssh (or $SHELL for local).
  2. Connects child stdin/stdout/stderr to a pseudo-terminal.
  3. Parent sits in a select() loop, relaying I/O between the
     real terminal and the PTY, while also monitoring the OUTPUT
     stream for shell prompts to detect command boundaries.
  4. Each detected command is handed to the Parser.
  5. When the session ends, the full command list is returned.
"""
from __future__ import annotations
import os
import pty
import select
import sys
import re
import signal
import termios
import tty
import fcntl
import struct
from dataclasses import dataclass, field
from typing import Callable, Optional


# ── data models ───────────────────────────────────────────────────────────────

@dataclass
class CapturedCommand:
    """A single command captured from the session."""
    raw:        str
    cwd:        str  = ""
    exit_code:  Optional[int] = None
    output:     str  = ""


@dataclass
class Session:
    """Container for a full recorded session."""
    host:       str
    user:       str
    commands:   list[CapturedCommand] = field(default_factory=list)


# ── prompt detection ──────────────────────────────────────────────────────────

# Matches common shell prompts:
#   user@host:/path$      bash
#   [user@host path]$     bash (alt)
#   user@host ~ %         zsh
#   (venv) user@host$     virtualenv
_PROMPT_RE = re.compile(
    r"(?:"
    r"\(.*?\)\s*"                   # optional virtualenv prefix
    r")?"
    r"(?:"
    r"\[?[\w\-\.]+@[\w\-\.]+"      # user@host
    r"[:\s]"
    r"[^\]$#%\n]*"                  # path
    r"\]?"
    r")"
    r"\s*[$#%❯➜►→]\s*$",           # prompt character
    re.MULTILINE,
)

# Fallback: bare prompt characters at end of line
_BARE_PROMPT_RE = re.compile(r"[$#%❯➜►→]\s*$", re.MULTILINE)


def _strip_ansi(text: str) -> str:
    return re.sub(r"\x1b\[[0-9;]*[mGKHF]|\x1b\[?[0-9;]*[hl]|\r", "", text)


def _get_terminal_size() -> tuple[int, int]:
    """Return (rows, cols) of the controlling terminal."""
    try:
        s = struct.pack("HHHH", 0, 0, 0, 0)
        t = fcntl.ioctl(sys.stdout.fileno(), termios.TIOCGWINSZ, s)
        rows, cols = struct.unpack("HHHH", t)[:2]
        return rows or 24, cols or 80
    except Exception:
        return 24, 80


# ── core recorder ─────────────────────────────────────────────────────────────

class Recorder:
    """
    Wraps an SSH (or local shell) session and captures commands.
    """

    def __init__(
        self,
        command: list[str],
        host:    str = "localhost",
        user:    str = "",
        on_command: Optional[Callable[[CapturedCommand], None]] = None,
    ):
        self.command    = command
        self.host       = host
        self.user       = user
        self.on_command = on_command
        self._commands: list[CapturedCommand] = []
        self._buf       = ""
        self._last_prompt_pos = 0

    # ── internal helpers ──────────────────────────────────────────────────────

    def _detect_commands(self, output_chunk: str) -> list[str]:
        """
        Given a chunk of terminal output, try to detect completed commands.

        Strategy:
        - We look for prompt → text → prompt sequences.
        - The text between two prompts is the command + its output.
        - We extract just the command line (first line after each prompt).
        """
        self._buf += _strip_ansi(output_chunk)
        detected = []

        # Find all prompt positions
        prompts = list(_PROMPT_RE.finditer(self._buf))
        if len(prompts) < 2:
            # Not enough prompts yet to detect a complete command
            return detected

        # For each pair of consecutive prompts, extract the command
        for i in range(len(prompts) - 1):
            p1_end   = prompts[i].end()
            p2_start = prompts[i + 1].start()

            # Only process prompts we haven't seen before
            if p1_end <= self._last_prompt_pos:
                continue

            segment  = self._buf[p1_end:p2_start].strip()
            lines    = segment.splitlines()
            if lines:
                cmd_line = lines[0].strip()
                if cmd_line and not cmd_line.startswith("#"):
                    detected.append(cmd_line)

        # Advance our position to the last processed prompt
        if prompts:
            self._last_prompt_pos = prompts[-2].end() if len(prompts) >= 2 else 0

        return detected

    # ── main recording loop ───────────────────────────────────────────────────

    def record(self) -> Session:
        """
        Start the session. Blocks until it exits.
        Returns a Session with all captured commands.
        """
        rows, cols = _get_terminal_size()

        # Save original terminal settings
        old_settings = None
        if sys.stdin.isatty():
            old_settings = termios.tcgetattr(sys.stdin.fileno())

        # Fork with a PTY
        child_pid, master_fd = pty.fork()

        if child_pid == 0:
            # ── child: exec the ssh/shell command ────────────────────────────
            os.execvp(self.command[0], self.command)
            sys.exit(1)  # unreachable unless exec fails

        # ── parent: relay I/O and sniff output ───────────────────────────────
        try:
            if sys.stdin.isatty():
                tty.setraw(sys.stdin.fileno())

            # Set PTY size to match the real terminal
            fcntl.ioctl(master_fd, termios.TIOCSWINSZ,
                        struct.pack("HHHH", rows, cols, 0, 0))

            # Forward SIGWINCH (terminal resize) to child
            def _resize(_sig, _frame):
                r2, c2 = _get_terminal_size()
                fcntl.ioctl(master_fd, termios.TIOCSWINSZ,
                            struct.pack("HHHH", r2, c2, 0, 0))
                os.kill(child_pid, signal.SIGWINCH)

            signal.signal(signal.SIGWINCH, _resize)

            output_accum = ""

            while True:
                try:
                    rlist, _, _ = select.select([sys.stdin, master_fd], [], [], 0.05)
                except (ValueError, OSError):
                    break

                if sys.stdin in rlist:
                    try:
                        data = os.read(sys.stdin.fileno(), 1024)
                        if data:
                            os.write(master_fd, data)
                    except OSError:
                        break

                if master_fd in rlist:
                    try:
                        data = os.read(master_fd, 4096)
                        if not data:
                            break
                        os.write(sys.stdout.fileno(), data)
                        sys.stdout.flush()

                        chunk = data.decode("utf-8", errors="replace")
                        output_accum += chunk

                        # Detect commands in the accumulating output
                        new_cmds = self._detect_commands(output_accum)
                        for cmd_line in new_cmds:
                            captured = CapturedCommand(raw=cmd_line)
                            self._commands.append(captured)
                            if self.on_command:
                                self.on_command(captured)

                    except OSError:
                        break

                # Check if child has exited
                try:
                    result = os.waitpid(child_pid, os.WNOHANG)
                    if result[0] != 0:
                        break
                except ChildProcessError:
                    break

        finally:
            if old_settings:
                try:
                    termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, old_settings)
                except Exception:
                    pass
            try:
                os.close(master_fd)
            except OSError:
                pass
            # Reap child
            try:
                os.waitpid(child_pid, 0)
            except ChildProcessError:
                pass
            signal.signal(signal.SIGWINCH, signal.SIG_DFL)

        return Session(
            host=self.host,
            user=self.user,
            commands=self._commands,
        )
