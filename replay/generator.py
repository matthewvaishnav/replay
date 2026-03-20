"""
replay/generator.py

Takes a Session (list of CapturedCommands) and produces a complete
Ansible playbook YAML string.
"""
from __future__ import annotations
import re
import yaml
from datetime import datetime, timezone
from replay.session import Session, CapturedCommand
from replay.mappers import map_command, map_comment


# ── skip list — commands that produce no useful Ansible task ─────────────────
_SKIP_PATTERNS = [
    re.compile(r"^(ls|ll|la|dir)\b"),
    re.compile(r"^(cat|less|more|head|tail|grep|awk)\b"),
    re.compile(r"^(pwd|whoami|id|uname|hostname|date|uptime|history)\b"),
    re.compile(r"^(echo|printf)\b(?!.*>>?|.*\|)"),  # echo without redirect
    re.compile(r"^(exit|logout|clear|reset)\b"),
    re.compile(r"^(cd|pushd|popd)\b"),
    re.compile(r"^(man|help|which|whereis|type)\b"),
    re.compile(r"^(ping|traceroute|nslookup|dig|host)\b"),
    re.compile(r"^(ps|top|htop|free|df|du|lsof|netstat|ss)\b"),
    re.compile(r"^(journalctl|dmesg|last|w|who)\b"),
    re.compile(r"^curl\s+-[a-zA-Z]*[IHs]"),          # curl -I / -H / HEAD requests
    re.compile(r"^\s*$"),
    re.compile(r"^#"),
]

_INTERESTING_PATTERNS = [
    re.compile(r"^(apt|apt-get|yum|dnf|zypper|pip|pip3|npm|yarn|gem)\b"),
    re.compile(r"^(systemctl|service)\b"),
    re.compile(r"^(mkdir|chmod|chown|cp|mv|ln|rm|touch)\b"),
    re.compile(r"^(useradd|adduser|usermod|groupadd|passwd|chpasswd)\b"),
    re.compile(r"^(git)\b"),
    re.compile(r"^(curl|wget)\b"),
    re.compile(r"^(ufw|iptables)\b"),
    re.compile(r"^(sysctl)\b"),
    re.compile(r"^(crontab)\b"),
    re.compile(r"echo.*>>?"),        # redirects
    re.compile(r"^(sed)\b"),
    re.compile(r"^(sudo)\b"),        # sudo wrapping an interesting command
]


def _should_skip(raw: str) -> bool:
    clean = raw.strip()
    return any(p.match(clean) for p in _SKIP_PATTERNS)


def _is_interesting(raw: str) -> bool:
    clean = raw.strip()
    # Strip sudo for pattern matching
    if clean.startswith("sudo "):
        clean = clean[5:].strip()
    return any(p.match(clean) for p in _INTERESTING_PATTERNS)


# ── deduplication ─────────────────────────────────────────────────────────────

def _dedup_tasks(tasks: list[dict]) -> list[dict]:
    """
    Remove obvious duplicate tasks (same module + same args).
    Keeps the last occurrence (later in session = final state).
    """
    seen = {}
    for task in tasks:
        # Use the task dict as a frozen key (exclude 'name')
        key_dict = {k: v for k, v in task.items() if k != "name"}
        try:
            key = str(sorted(str(key_dict)))
        except Exception:
            key = str(key_dict)
        seen[key] = task
    return list(seen.values())


# ── ordering ──────────────────────────────────────────────────────────────────

_ORDER_PRIORITY = {
    "ansible.builtin.package": 10,
    "ansible.builtin.pip":     11,
    "community.general.npm":   12,
    "ansible.builtin.group":   20,
    "ansible.builtin.user":    21,
    "ansible.builtin.file":    30,
    "ansible.builtin.copy":    31,
    "ansible.builtin.replace": 32,
    "ansible.builtin.lineinfile": 33,
    "ansible.builtin.template":34,
    "ansible.builtin.git":     40,
    "ansible.builtin.get_url": 41,
    "community.general.ufw":   50,
    "ansible.builtin.iptables":51,
    "ansible.posix.sysctl":    60,
    "ansible.builtin.service": 70,
    "ansible.builtin.cron":    80,
    "ansible.builtin.shell":   99,   # last resort
}


def _task_priority(task: dict) -> int:
    for module in _ORDER_PRIORITY:
        if module in task:
            return _ORDER_PRIORITY[module]
    return 50


def _sort_tasks(tasks: list[dict]) -> list[dict]:
    """Re-order tasks into a logical provisioning sequence."""
    return sorted(tasks, key=_task_priority)


# ── YAML helpers ──────────────────────────────────────────────────────────────

class _CleanDumper(yaml.Dumper):
    """YAML dumper that produces clean, human-readable output."""
    def represent_str(self, data):
        if "\n" in data:
            return self.represent_scalar("tag:yaml.org,2002:str", data, style="|")
        return self.represent_scalar("tag:yaml.org,2002:str", data)

    def ignore_aliases(self, data):
        return True


_CleanDumper.add_representer(str, _CleanDumper.represent_str)


def _to_yaml(data) -> str:
    return yaml.dump(
        data,
        Dumper=_CleanDumper,
        default_flow_style=False,
        allow_unicode=True,
        sort_keys=False,
        indent=2,
        width=120,
    )


# ── main generator ────────────────────────────────────────────────────────────

def generate(session: Session, sort: bool = True, dedup: bool = True) -> str:
    """
    Convert a Session into an Ansible playbook YAML string.

    Args:
        session:  Recorded session from Recorder.record()
        sort:     Re-order tasks into logical provisioning order
        dedup:    Remove duplicate tasks
    """
    tasks      = []
    unmapped   = []
    skipped    = []

    for captured in session.commands:
        raw = captured.raw.strip()

        if _should_skip(raw):
            skipped.append(raw)
            continue

        mapped = map_command(raw)

        if mapped:
            tasks.extend(mapped)
        elif _is_interesting(raw):
            # Interesting but no mapper — add as shell task with a note
            tasks.append(map_comment(raw))
            unmapped.append(raw)

    if dedup:
        tasks = _dedup_tasks(tasks)

    if sort:
        tasks = _sort_tasks(tasks)

    # ── build playbook structure ──────────────────────────────────────────────
    timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    host_desc = f"{session.user}@{session.host}" if session.user else session.host

    playbook = [
        {
            "name": f"Playbook generated by replay from session on {host_desc}",
            "hosts": "all",
            "become": True,
            "gather_facts": True,
            "vars": {
                "# replay_generated": timestamp,
                "# original_host":   host_desc,
                "# total_commands":  len(session.commands),
                "# mapped_tasks":    len(tasks),
                "# skipped_readonly": len(skipped),
                "# unmapped":        len(unmapped),
            },
            "tasks": tasks,
        }
    ]

    # ── header comment ────────────────────────────────────────────────────────
    header = f"""\
---
# ╔══════════════════════════════════════════════════════════════════════╗
# ║  replay — auto-generated Ansible playbook                           ║
# ║  Generated : {timestamp:<54}║
# ║  From host : {host_desc:<54}║
# ║  Commands  : {len(session.commands):<3}  →  Mapped: {len(tasks):<3}  Skipped (read-only): {len(skipped):<3}  ║
# ╚══════════════════════════════════════════════════════════════════════╝
#
# REVIEW BEFORE RUNNING:
#   1. Check all paths are correct for your target hosts
#   2. Review tasks marked "# MANUAL" — they need human attention
#   3. Fill in any {{ PLACEHOLDER }} variables
#   4. Test with --check --diff first: ansible-playbook playbook.yml --check --diff
#
"""

    body = _to_yaml(playbook)
    return header + body


def summary(session: Session) -> dict:
    """Return a summary dict about what was captured — useful for display."""
    total    = len(session.commands)
    mapped   = 0
    skipped  = 0
    unmapped = 0

    for cap in session.commands:
        raw = cap.raw.strip()
        if _should_skip(raw):
            skipped += 1
        elif map_command(raw):
            mapped += 1
        elif _is_interesting(raw):
            unmapped += 1
        else:
            skipped += 1

    return {
        "total_commands":  total,
        "mapped_to_tasks": mapped,
        "skipped_readonly": skipped,
        "needs_review":    unmapped,
        "host":            session.host,
        "user":            session.user,
    }
