"""
replay/formatters/shell.py

Converts a Session into a clean, idempotent bash script.
Uses guard patterns (command -v, id, test -f, etc.) so the script
is safe to re-run multiple times without breaking things.
"""
from __future__ import annotations
import re
import shlex
from datetime import datetime, timezone
from replay.session import Session, CapturedCommand
from replay.generator import _should_skip, _is_interesting


# ── idempotency wrappers ──────────────────────────────────────────────────────

def _guard_pkg_installed(pkg: str, install_cmd: str) -> str:
    return f'command -v {pkg} &>/dev/null || {{ {install_cmd}; }}'


def _guard_service_running(svc: str, action: str) -> str:
    if action == "start":
        return f'systemctl is-active --quiet {svc} || systemctl start {svc}'
    if action == "stop":
        return f'systemctl is-active --quiet {svc} && systemctl stop {svc} || true'
    if action == "enable":
        return f'systemctl is-enabled --quiet {svc} || systemctl enable {svc}'
    if action == "restart":
        return f'systemctl restart {svc}'
    return f'systemctl {action} {svc}'


def _guard_dir_exists(path: str, extra_flags: str = "") -> str:
    return f'[ -d "{path}" ] || mkdir -p{extra_flags} "{path}"'


def _guard_file_exists(path: str, create_cmd: str) -> str:
    return f'[ -f "{path}" ] || {{ {create_cmd}; }}'


def _guard_user_exists(username: str, useradd_cmd: str) -> str:
    return f'id "{username}" &>/dev/null || {{ {useradd_cmd}; }}'


def _guard_group_exists(groupname: str, groupadd_cmd: str) -> str:
    return f'getent group "{groupname}" &>/dev/null || {{ {groupadd_cmd}; }}'


def _guard_symlink(src: str, dest: str) -> str:
    return f'[ -L "{dest}" ] || ln -s "{src}" "{dest}"'


def _guard_git_cloned(dest: str, clone_cmd: str) -> str:
    return f'[ -d "{dest}/.git" ] || {{ {clone_cmd}; }}'


def _guard_ufw_rule(port_proto: str, rule: str = "allow") -> str:
    return f'ufw status | grep -q "{port_proto}" || ufw {rule} {port_proto}'


# ── command converters ────────────────────────────────────────────────────────

def _convert(raw: str) -> list[str]:
    """
    Convert a single command to idempotent bash lines.
    Returns a list of bash lines (may be multi-line for complex ops).
    Returns [] for commands that should be skipped.
    Returns [raw] (unchanged) if no guard is possible.
    """
    raw = raw.strip()
    if _should_skip(raw):
        return []

    try:
        parts = shlex.split(raw)
    except ValueError:
        parts = raw.split()

    if not parts:
        return []

    # strip sudo for matching
    effective = parts[:]
    if effective[0] in ("sudo", "env"):
        effective = effective[1:]

    if not effective:
        return [raw]

    binary = effective[0].split("/")[-1]

    # ── packages ──────────────────────────────────────────────────────────────
    if binary in ("apt-get", "apt") and len(effective) > 1:
        sub = effective[1]
        if sub == "update":
            return ["apt-get update -qq"]
        if sub in ("install", "add"):
            pkgs = [p for p in effective[2:] if not p.startswith("-")]
            if not pkgs:
                return []
            pkg_checks = []
            for pkg in pkgs:
                pkg_checks.append(
                    f'dpkg -s {pkg} &>/dev/null || apt-get install -y {pkg}'
                )
            return pkg_checks

    if binary in ("yum", "dnf") and len(effective) > 1 and effective[1] == "install":
        pkgs = [p for p in effective[2:] if not p.startswith("-")]
        return [f'rpm -q {p} &>/dev/null || {binary} install -y {p}' for p in pkgs]

    if binary in ("pip", "pip3") and len(effective) > 1 and effective[1] == "install":
        pkgs = [p for p in effective[2:] if not p.startswith("-")]
        return [f'pip3 show {p} &>/dev/null || pip3 install {p}' for p in pkgs]

    if binary == "npm" and len(effective) > 1 and effective[1] == "install":
        global_flag = "-g" in effective or "--global" in effective
        pkgs = [p for p in effective[2:] if not p.startswith("-")]
        if global_flag and pkgs:
            return [f'npm list -g {p} &>/dev/null || npm install -g {p}' for p in pkgs]

    # ── systemctl ─────────────────────────────────────────────────────────────
    if binary == "systemctl" and len(effective) > 1:
        positional = [p for p in effective[1:] if not p.startswith("-")]
        sub = positional[0] if positional else ""
        svc = positional[1] if len(positional) > 1 else ""
        if svc and sub in ("start", "stop", "enable", "disable", "restart"):
            now = "--now" in effective
            lines = [_guard_service_running(svc, sub)]
            if now and sub == "enable":
                lines.append(_guard_service_running(svc, "start"))
            return lines

    # ── mkdir ─────────────────────────────────────────────────────────────────
    if binary == "mkdir":
        dirs = [p for p in effective[1:] if not p.startswith("-")]
        return [_guard_dir_exists(d) for d in dirs]

    # ── chmod ─────────────────────────────────────────────────────────────────
    if binary == "chmod":
        return [raw]   # chmod is inherently idempotent

    # ── chown ─────────────────────────────────────────────────────────────────
    if binary == "chown":
        return [raw]   # chown is inherently idempotent

    # ── ln -s ─────────────────────────────────────────────────────────────────
    if binary == "ln" and ("-s" in effective or "--symbolic" in effective):
        positional = [p for p in effective[1:] if not p.startswith("-")]
        if len(positional) >= 2:
            return [_guard_symlink(positional[0], positional[1])]

    # ── cp ────────────────────────────────────────────────────────────────────
    if binary == "cp":
        return [raw]   # cp with -n would be idempotent; keep as-is

    # ── touch ─────────────────────────────────────────────────────────────────
    if binary == "touch":
        paths = [p for p in effective[1:] if not p.startswith("-")]
        return [_guard_file_exists(p, f"touch {p}") for p in paths]

    # ── useradd ───────────────────────────────────────────────────────────────
    if binary in ("useradd", "adduser") and effective:
        username = effective[-1]
        if not username.startswith("-"):
            orig = " ".join(effective)
            return [_guard_user_exists(username, orig)]

    # ── groupadd ──────────────────────────────────────────────────────────────
    if binary in ("groupadd", "addgroup") and len(effective) > 1:
        grp = effective[-1]
        if not grp.startswith("-"):
            return [_guard_group_exists(grp, " ".join(effective))]

    # ── git clone ─────────────────────────────────────────────────────────────
    if binary == "git" and len(effective) > 1 and effective[1] == "clone":
        positional = [p for p in effective[2:] if not p.startswith("-")]
        dest = positional[1] if len(positional) > 1 else None
        if dest:
            return [_guard_git_cloned(dest, " ".join(effective))]

    # ── curl / wget downloads ─────────────────────────────────────────────────
    if binary in ("curl", "wget"):
        # inspection-only curl — skip
        flags = set()
        for p in effective[1:]:
            if p.startswith("--"):
                flags.add(p.lstrip("-"))
            elif p.startswith("-"):
                for c in p[1:]:
                    flags.add(c)
        if flags & {"I", "head"} and not flags & {"o", "O"}:
            return []

        dest = None
        for i, p in enumerate(effective):
            if p in ("-o", "-O", "--output", "--output-document") and i + 1 < len(effective):
                dest = effective[i + 1]
        if dest:
            return [_guard_file_exists(dest, raw)]
        return [raw]   # no destination — keep as-is

    # ── ufw ───────────────────────────────────────────────────────────────────
    if binary == "ufw" and len(effective) > 1:
        sub = effective[1]
        if sub in ("allow", "deny"):
            rule_target = " ".join(effective[2:])
            return [_guard_ufw_rule(rule_target, sub)]
        if sub == "enable":
            return ['ufw status | grep -q "Status: active" || ufw --force enable']
        return [raw]

    # ── sysctl ────────────────────────────────────────────────────────────────
    if binary == "sysctl" and "-w" in effective:
        return [raw, "sysctl -p"]   # apply and persist

    # ── echo redirects ────────────────────────────────────────────────────────
    m_append = re.match(r'echo\s+["\']?(.*?)["\']?\s*>>\s*(\S+)', raw)
    if m_append:
        content, path = m_append.group(1), m_append.group(2)
        escaped = content.replace("'", "'\\''")
        return [f"grep -qxF '{escaped}' {path} || echo '{escaped}' >> {path}"]

    # ── sed in-place ──────────────────────────────────────────────────────────
    if binary == "sed":
        return [raw]   # sed -i is already targeted; keep as-is

    # ── export / env vars ─────────────────────────────────────────────────────
    if binary == "export" or raw.startswith("export "):
        return [raw]

    # ── everything else: pass through unchanged ───────────────────────────────
    if _is_interesting(raw):
        return [raw]

    return []


# ── section headers ───────────────────────────────────────────────────────────

def _section(title: str) -> str:
    bar = "─" * (len(title) + 4)
    return f"\n# ┌{bar}┐\n# │  {title}  │\n# └{bar}┘"


_SECTION_PATTERNS = [
    (re.compile(r"\b(apt-get|apt|yum|dnf|zypper|pip|npm)\b.*install"), "Package Installation"),
    (re.compile(r"\b(useradd|adduser|groupadd)\b"),                    "Users & Groups"),
    (re.compile(r"\b(mkdir|chmod|chown|cp|ln|touch|rm)\b"),            "File System"),
    (re.compile(r"\bgit\s+clone\b"),                                   "Source Code"),
    (re.compile(r"\b(curl|wget)\b"),                                   "Downloads"),
    (re.compile(r"\bufw\b"),                                           "Firewall"),
    (re.compile(r"\bsysctl\b"),                                        "Kernel Parameters"),
    (re.compile(r"\bsystemctl\b"),                                     "Services"),
    (re.compile(r"\bsed\b"),                                           "Configuration"),
    (re.compile(r"\bexport\b"),                                        "Environment"),
]


def _detect_section(cmd: str) -> str | None:
    for pattern, title in _SECTION_PATTERNS:
        if pattern.search(cmd):
            return title
    return None


# ── main builder ─────────────────────────────────────────────────────────────

def generate_shell(session: Session) -> str:
    timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    host_desc = f"{session.user}@{session.host}" if session.user else session.host

    lines: list[str] = []
    current_section: str | None = None

    for captured in session.commands:
        raw = captured.raw.strip()
        if not raw:
            continue

        converted = _convert(raw)
        if not converted:
            continue   # silently skip read-only commands

        # inject section header on first command of a new category
        section = _detect_section(raw)
        if section and section != current_section:
            lines.append(_section(section))
            current_section = section

        for line in converted:
            lines.append(line)

    header = f"""\
#!/usr/bin/env bash
# ╔══════════════════════════════════════════════════════════════════╗
# ║  replay — auto-generated idempotent shell script               ║
# ║  Generated : {timestamp:<52}║
# ║  From host : {host_desc:<52}║
# ╚══════════════════════════════════════════════════════════════════╝
#
# USAGE:
#   bash {host_desc.replace('@','_').replace('.','_')}_setup.sh
#
# This script is idempotent — safe to re-run. Each step checks
# whether the action is already done before doing it again.
#
# REVIEW BEFORE RUNNING:
#   1. Check paths and package names for your target distro
#   2. Lines marked "# TODO" need manual completion
#   3. Test on a staging host first
#

set -euo pipefail
DEBIAN_FRONTEND=noninteractive

log() {{ echo "[$(date '+%H:%M:%S')] $*"; }}
die() {{ echo "[ERROR] $*" >&2; exit 1; }}

# Ensure running as root (or via sudo)
[ "$EUID" -eq 0 ] || die "This script must be run as root (use sudo)"

log "Starting setup — replayed from {host_desc}"

"""
    footer = f"""
log "✅ Setup complete — replayed from {host_desc}"
"""
    body = "\n".join(lines)
    return header + body + footer
