"""
replay/cli.py — main entry point

Usage:
    replay user@hostname                # record an SSH session
    replay --local                      # record the current shell
    replay --file commands.txt          # convert a text file of commands (one per line)
    replay --history [n]                # convert last n commands from bash/zsh history
    replay --out playbook.yml           # output path (default: ./replay_<host>_<ts>.yml)
    replay --no-sort                    # disable task reordering
    replay --no-dedup                   # keep duplicate tasks
    replay --show                       # print playbook to stdout instead of saving
"""
from __future__ import annotations
import argparse
import os
import sys
import re
from datetime import datetime
from pathlib import Path


def _print_summary(s: dict) -> None:
    try:
        from rich.console import Console
        from rich.panel import Panel
        from rich.table import Table
        from rich import box
        c = Console(stderr=True)
        tbl = Table(box=box.SIMPLE, show_header=False)
        tbl.add_column(style="cyan bold")
        tbl.add_column(style="white")
        tbl.add_row("Host",              s["host"])
        tbl.add_row("User",              s["user"] or "(unknown)")
        tbl.add_row("Total commands",    str(s["total_commands"]))
        tbl.add_row("Mapped to tasks",   str(s["mapped_to_tasks"]))
        tbl.add_row("Skipped (read-only)", str(s["skipped_readonly"]))
        tbl.add_row("Needs manual review", str(s["needs_review"]))
        c.print()
        c.print(Panel(tbl, title="[bold green]✅ replay complete[/bold green]", border_style="green"))
    except ImportError:
        print("\n--- replay summary ---")
        for k, v in s.items():
            print(f"  {k}: {v}")


def _from_file(path: str) -> "Session":
    """Load commands from a plain text file (one command per line)."""
    from replay.session import Session, CapturedCommand
    lines = Path(path).read_text(encoding="utf-8").splitlines()
    commands = [
        CapturedCommand(raw=line.strip())
        for line in lines
        if line.strip() and not line.startswith("#")
    ]
    return Session(host=Path(path).name, user=os.getenv("USER", ""), commands=commands)


def _from_history(n: int) -> "Session":
    """Read the last n commands from shell history."""
    from replay.session import Session, CapturedCommand

    # Try zsh history first, then bash
    history_file = None
    for candidate in (
        Path.home() / ".zsh_history",
        Path.home() / ".bash_history",
        Path(os.environ.get("HISTFILE", "")),
    ):
        if candidate and candidate.exists():
            history_file = candidate
            break

    if not history_file:
        print("Could not find shell history file.", file=sys.stderr)
        sys.exit(1)

    raw_text = history_file.read_text(encoding="utf-8", errors="replace")

    # zsh history format: ": timestamp:duration;command"
    zsh_re   = re.compile(r"^: \d+:\d+;(.+)$", re.MULTILINE)
    zsh_cmds = zsh_re.findall(raw_text)

    if zsh_cmds:
        lines = zsh_cmds[-n:]
    else:
        # Bash: plain lines
        lines = [l for l in raw_text.splitlines() if l.strip()][-n:]

    commands = [CapturedCommand(raw=line.strip()) for line in lines if line.strip()]
    return Session(
        host="localhost (from history)",
        user=os.getenv("USER", ""),
        commands=commands,
    )


def _record_ssh(target: str, extra_ssh_args: list[str]) -> "Session":
    """Record a live SSH session."""
    from replay.session import Recorder

    # Parse user@host
    if "@" in target:
        user, host = target.split("@", 1)
    else:
        user, host = os.getenv("USER", ""), target

    try:
        from rich.console import Console
        Console(stderr=True).print(
            f"\n[bold cyan]🎬 replay[/bold cyan] — recording SSH session to "
            f"[bold]{target}[/bold]\n"
            f"[dim]All commands will be captured. Type 'exit' to end recording.[/dim]\n"
        )
    except ImportError:
        print(f"\n[replay] Recording SSH session to {target}", file=sys.stderr)
        print("[replay] Type 'exit' to end recording.\n", file=sys.stderr)

    cmd = ["ssh"] + extra_ssh_args + [target]
    recorder = Recorder(command=cmd, host=host, user=user)
    return recorder.record()


def _record_local() -> "Session":
    """Record a local shell session."""
    from replay.session import Recorder
    import os

    shell = os.environ.get("SHELL", "/bin/bash")
    host  = os.uname().nodename
    user  = os.environ.get("USER", "")

    try:
        from rich.console import Console
        Console(stderr=True).print(
            f"\n[bold cyan]🎬 replay[/bold cyan] — recording local shell session\n"
            f"[dim]All commands will be captured. Type 'exit' to end recording.[/dim]\n"
        )
    except ImportError:
        print("\n[replay] Recording local session. Type 'exit' to end.\n", file=sys.stderr)

    recorder = Recorder(command=[shell], host=host, user=user)
    return recorder.record()


def _default_outpath(session) -> str:
    ts   = datetime.now().strftime("%Y%m%d_%H%M%S")
    host = re.sub(r"[^\w\-]", "_", session.host)
    return f"replay_{host}_{ts}.yml"


def main(argv=None):
    if argv is None:
        argv = sys.argv[1:]

    parser = argparse.ArgumentParser(
        prog="replay",
        description="Record a shell/SSH session and generate an Ansible playbook",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  replay user@10.0.0.5                    # Record SSH session
  replay --local                           # Record local shell
  replay --file setup_commands.txt         # Convert a text file
  replay --history 50                      # Last 50 shell history commands
  replay user@host --out configure.yml     # Custom output file
  replay user@host --show                  # Print to stdout
        """,
    )

    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("target",        nargs="?",       help="SSH target: user@host")
    group.add_argument("--local",       action="store_true", help="Record local shell")
    group.add_argument("--file",        metavar="PATH",  help="Convert commands from a text file")
    group.add_argument("--history",     metavar="N",     type=int, nargs="?", const=50,
                       help="Convert last N shell history commands (default: 50)")
    group.add_argument("--diff",        metavar="PATH",  nargs=2,
                       help="Compare two session/command files and show delta")
    group.add_argument("--serve",       action="store_true",
                       help="Start the web UI session browser")

    parser.add_argument("--port",       metavar="PORT",  type=int, default=7842,
                        help="Port for replay serve (default: 7842)")
    parser.add_argument("--sessions-dir", metavar="DIR", default=".",
                        help="Directory to scan for session files (for replay serve)")
    parser.add_argument("--out",        metavar="PATH",  help="Output file path")
    parser.add_argument("--show",       action="store_true", help="Print to stdout")
    parser.add_argument("--format",     metavar="FMT",   default="ansible",
                        choices=["ansible", "shell", "terraform"],
                        help="Output format: ansible (default), shell, terraform")
    parser.add_argument("--no-sort",    action="store_true", help="Disable task reordering")
    parser.add_argument("--no-dedup",   action="store_true", help="Keep duplicate tasks")
    parser.add_argument("--ssh",        metavar="ARGS",  default="",
                        help="Extra SSH arguments (quoted, e.g. --ssh '-p 2222 -i key.pem')")

    args = parser.parse_args(argv)

    # ── serve ─────────────────────────────────────────────────────────────────
    if args.serve:
        from replay.serve import serve
        serve(port=args.port, sessions_dir=Path(args.sessions_dir))
        return 0

    # ── diff ──────────────────────────────────────────────────────────────────
    if args.diff:
        from replay.diff import diff_sessions, render_diff_terminal, generate_diff_playbook, generate_diff_shell
        session_a = _from_file(args.diff[0])
        session_b = _from_file(args.diff[1])
        result    = diff_sessions(session_a, session_b)
        render_diff_terminal(result, session_a, session_b)

        fmt = args.format
        if args.out or args.show:
            if fmt == "ansible":
                content = generate_diff_playbook(result, session_b)
            else:
                content = generate_diff_shell(result)

            if args.show:
                print(content)
            else:
                Path(args.out).write_text(content, encoding="utf-8")
                try:
                    from rich.console import Console
                    Console(stderr=True).print(f"[green]📄 Delta saved → [cyan]{args.out}[/cyan][/green]")
                except ImportError:
                    print(f"[replay] Saved → {args.out}")
        return 0

    # ── get the session ───────────────────────────────────────────────────────
    if args.file:
        session = _from_file(args.file)
    elif args.history is not None:
        session = _from_history(args.history)
    elif args.local:
        session = _record_local()
    elif args.target:
        extra = args.ssh.split() if args.ssh else []
        session = _record_ssh(args.target, extra)
    else:
        parser.print_help()
        return 1

    # ── generate output ───────────────────────────────────────────────────────
    fmt = args.format

    if fmt == "ansible":
        from replay.generator import generate, summary
        content = generate(
            session,
            sort  = not args.no_sort,
            dedup = not args.no_dedup,
        )
        default_ext = "yml"

    elif fmt == "shell":
        from replay.formatters.shell import generate_shell
        from replay.generator import summary
        content     = generate_shell(session)
        default_ext = "sh"

    elif fmt == "terraform":
        from replay.formatters.terraform import generate_terraform
        from replay.generator import summary
        content     = generate_terraform(session)
        default_ext = "tf"

    else:
        print(f"Unknown format: {fmt}", file=sys.stderr)
        return 1

    # ── output ────────────────────────────────────────────────────────────────
    def _default_outpath_ext(session, ext) -> str:
        ts   = datetime.now().strftime("%Y%m%d_%H%M%S")
        host = re.sub(r"[^\w\-]", "_", session.host)
        return f"replay_{host}_{ts}.{ext}"

    if args.show:
        print(content)
    else:
        out_path = args.out or _default_outpath_ext(session, default_ext)
        Path(out_path).write_text(content, encoding="utf-8")
        if default_ext == "sh":
            os.chmod(out_path, 0o755)

        try:
            from rich.console import Console
            fmt_label = {"ansible": "Ansible playbook", "shell": "Shell script",
                         "terraform": "Terraform config"}[fmt]
            Console(stderr=True).print(
                f"\n[bold green]📄 {fmt_label} saved →[/bold green] [cyan]{out_path}[/cyan]"
            )
        except ImportError:
            print(f"\n[replay] Saved → {out_path}", file=sys.stderr)

    # ── print summary ─────────────────────────────────────────────────────────
    s = summary(session)
    _print_summary(s)

    if s["needs_review"] > 0:
        try:
            from rich.console import Console
            Console(stderr=True).print(
                f"[yellow]⚠  {s['needs_review']} command(s) couldn't be mapped to "
                f"idempotent modules — search the playbook for '# MANUAL'[/yellow]"
            )
        except ImportError:
            print(f"[!] {s['needs_review']} commands need manual review (search '# MANUAL')")

    return 0


if __name__ == "__main__":
    sys.exit(main())
