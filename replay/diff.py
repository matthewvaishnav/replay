"""
replay/diff.py

Compare two recorded sessions (or two command files) and show:
  - Commands present in session B but NOT in session A  (additions)
  - Commands present in session A but NOT in session B  (removals)
  - Commands that appear in both but in a different form (modifications)

Usage:
    replay --diff session_a.txt session_b.txt
    replay --diff session_a.txt session_b.txt --format ansible
    replay --diff session_a.txt session_b.txt --out delta_playbook.yml
"""
from __future__ import annotations
import difflib
from dataclasses import dataclass, field
from replay.session import Session, CapturedCommand
from replay.mappers import map_command
from replay.generator import _should_skip as should_skip, _is_interesting as is_interesting


# ── change model ──────────────────────────────────────────────────────────────

@dataclass
class CommandChange:
    kind:    str    # "added" | "removed" | "modified"
    before:  str    # empty for "added"
    after:   str    # empty for "removed"
    mapped:  list[dict] = field(default_factory=list)   # ansible tasks for the change


@dataclass
class DiffResult:
    added:    list[str]          = field(default_factory=list)
    removed:  list[str]          = field(default_factory=list)
    changes:  list[CommandChange] = field(default_factory=list)
    session_a_count: int         = 0
    session_b_count: int         = 0


# ── helpers ───────────────────────────────────────────────────────────────────

def _normalise(cmd: str) -> str:
    """Strip sudo, extra whitespace, trailing punctuation for comparison."""
    cmd = cmd.strip()
    if cmd.startswith("sudo "):
        cmd = cmd[5:].strip()
    return " ".join(cmd.split())


def _interesting_commands(session: Session) -> list[str]:
    """Return only commands that are worth tracking (not read-only noise)."""
    result = []
    for c in session.commands:
        raw = c.raw.strip()
        if not raw or should_skip(raw):
            continue
        if is_interesting(raw) or map_command(raw):
            result.append(raw)
    return result


# ── diff engine ───────────────────────────────────────────────────────────────

def diff_sessions(session_a: Session, session_b: Session) -> DiffResult:
    """
    Compare two sessions and return a DiffResult describing what changed.

    Strategy:
    - Normalise both command lists.
    - Use difflib.SequenceMatcher on the normalised commands.
    - 'equal' → unchanged
    - 'insert' → added in B
    - 'delete' → removed from A
    - 'replace' → modified
    """
    cmds_a = _interesting_commands(session_a)
    cmds_b = _interesting_commands(session_b)

    norm_a = [_normalise(c) for c in cmds_a]
    norm_b = [_normalise(c) for c in cmds_b]

    result = DiffResult(
        session_a_count=len(cmds_a),
        session_b_count=len(cmds_b),
    )

    sm = difflib.SequenceMatcher(None, norm_a, norm_b, autojunk=False)

    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            continue

        elif tag == "insert":
            for raw in cmds_b[j1:j2]:
                result.added.append(raw)
                result.changes.append(CommandChange(
                    kind="added",
                    before="",
                    after=raw,
                    mapped=map_command(raw) or [],
                ))

        elif tag == "delete":
            for raw in cmds_a[i1:i2]:
                result.removed.append(raw)
                result.changes.append(CommandChange(
                    kind="removed",
                    before=raw,
                    after="",
                    mapped=[],
                ))

        elif tag == "replace":
            # Pair up changes where possible
            a_chunk = cmds_a[i1:i2]
            b_chunk = cmds_b[j1:j2]
            max_len = max(len(a_chunk), len(b_chunk))
            for idx in range(max_len):
                before = a_chunk[idx] if idx < len(a_chunk) else ""
                after  = b_chunk[idx] if idx < len(b_chunk) else ""
                kind   = "modified" if before and after else ("added" if after else "removed")
                result.changes.append(CommandChange(
                    kind=kind,
                    before=before,
                    after=after,
                    mapped=map_command(after) if after else [],
                ))
                if after and kind == "added":
                    result.added.append(after)
                elif before and kind == "removed":
                    result.removed.append(before)

    return result


# ── formatters ────────────────────────────────────────────────────────────────

def render_diff_terminal(result: DiffResult, session_a: Session, session_b: Session) -> None:
    """Pretty-print the diff to the terminal."""
    try:
        from rich.console import Console
        from rich.table import Table
        from rich.panel import Panel
        from rich import box
        c = Console()
    except ImportError:
        _render_plain(result)
        return

    c.print()
    c.rule(f"[bold cyan]🔍 replay diff[/bold cyan]")
    c.print()

    c.print(
        f"  [bold]Session A:[/bold] {session_a.user}@{session_a.host} "
        f"([dim]{result.session_a_count} commands[/dim])"
    )
    c.print(
        f"  [bold]Session B:[/bold] {session_b.user}@{session_b.host} "
        f"([dim]{result.session_b_count} commands[/dim])"
    )
    c.print()

    added   = [ch for ch in result.changes if ch.kind == "added"]
    removed = [ch for ch in result.changes if ch.kind == "removed"]
    modified= [ch for ch in result.changes if ch.kind == "modified"]

    if not result.changes:
        c.print("[green]✅ Sessions are identical (in terms of meaningful commands)[/green]")
        return

    # Summary panel
    c.print(Panel(
        f"[green]+{len(added)} added[/green]   "
        f"[red]-{len(removed)} removed[/red]   "
        f"[yellow]~{len(modified)} modified[/yellow]",
        title="[bold]Change Summary[/bold]", border_style="blue",
    ))
    c.print()

    # Changes table
    tbl = Table(box=box.SIMPLE_HEAVY, border_style="blue", show_lines=True)
    tbl.add_column("",        width=3)
    tbl.add_column("Before (A)", style="dim red",    max_width=50)
    tbl.add_column("After (B)",  style="dim green",  max_width=50)
    tbl.add_column("Ansible module", style="cyan",   max_width=35)

    for ch in result.changes:
        icon = {"added": "[green]+[/green]", "removed": "[red]-[/red]",
                "modified": "[yellow]~[/yellow]"}[ch.kind]
        module = ""
        if ch.mapped:
            keys   = [k for k in ch.mapped[0] if k != "name"]
            module = keys[0] if keys else ""

        tbl.add_row(icon, ch.before[:50] or "—", ch.after[:50] or "—", module)

    c.print(tbl)


def _render_plain(result: DiffResult) -> None:
    for ch in result.changes:
        symbol = {"added": "+", "removed": "-", "modified": "~"}[ch.kind]
        if ch.before:
            print(f"{symbol} BEFORE: {ch.before}")
        if ch.after:
            print(f"{symbol} AFTER:  {ch.after}")
        print()


def generate_diff_playbook(result: DiffResult, session_b: Session) -> str:
    """
    Generate an Ansible playbook containing ONLY the changes from session A→B.
    Removals become 'state: absent' tasks where possible.
    """
    from replay.session import Session, CapturedCommand
    from replay.generator import generate, summary

    # Build a synthetic session containing only the delta
    delta_commands = []
    for ch in result.changes:
        if ch.kind in ("added", "modified") and ch.after:
            delta_commands.append(CapturedCommand(raw=ch.after))
        elif ch.kind == "removed" and ch.before:
            # Try to generate a removal task
            delta_commands.append(CapturedCommand(raw=f"# REMOVED: {ch.before}"))

    delta_session = Session(
        host=f"{session_b.host} (delta from diff)",
        user=session_b.user,
        commands=delta_commands,
    )

    return generate(delta_session)


def generate_diff_shell(result: DiffResult) -> str:
    """Generate an idempotent shell script containing only the delta."""
    from replay.formatters.shell import _convert, _detect_section, _section

    lines = [
        "#!/usr/bin/env bash",
        "# replay diff — delta shell script (apply changes from A to B)",
        "# Generated by: replay --diff",
        "set -euo pipefail",
        "",
    ]

    current_section = None
    for ch in result.changes:
        if ch.kind == "removed":
            lines.append(f"# REMOVED from session A: {ch.before}")
            continue
        if ch.kind in ("added", "modified") and ch.after:
            sec = _detect_section(ch.after)
            if sec and sec != current_section:
                lines.append(_section(sec))
                current_section = sec
            converted = _convert(ch.after)
            if converted:
                if ch.kind == "modified":
                    lines.append(f"# CHANGED (was: {ch.before[:60]})")
                lines.extend(converted)

    return "\n".join(lines) + "\n"
