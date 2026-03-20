"""
replay/mappers/

Each mapper handles a family of shell commands and returns an Ansible task dict
(or list of task dicts) that reproduces the same effect idempotently.

Public API:
    map_command(raw: str) -> list[dict] | None
        Returns a list of Ansible task dicts, or None if no mapper matched.
"""
from __future__ import annotations
import re
import shlex
from typing import Optional


# ── helpers ───────────────────────────────────────────────────────────────────

def _args(raw: str) -> list[str]:
    try:
        return shlex.split(raw)
    except ValueError:
        return raw.split()


def _flags(parts: list[str]) -> set[str]:
    """Return all flags (starting with -) from a command."""
    flags = set()
    for p in parts:
        if p.startswith("--"):
            flags.add(p.lstrip("-"))
        elif p.startswith("-") and len(p) > 1:
            for c in p[1:]:
                flags.add(c)
    return flags


def _positional(parts: list[str]) -> list[str]:
    """Return non-flag arguments."""
    result = []
    skip_next = False
    for p in parts[1:]:
        if skip_next:
            skip_next = False
            continue
        if p.startswith("-"):
            skip_next = False
            continue
        result.append(p)
    return result


# ══════════════════════════════════════════════════════════════════════════════
# Package managers
# ══════════════════════════════════════════════════════════════════════════════

_PKG_MANAGERS = {
    "apt-get": "apt",
    "apt":     "apt",
    "yum":     "yum",
    "dnf":     "dnf",
    "zypper":  "zypper",
    "pacman":  "pacman",
    "pip":     "pip",
    "pip3":    "pip",
    "npm":     "npm",
    "yarn":    "yarn",
    "gem":     "gem",
    "brew":    "homebrew",
}

_PKG_INSTALL_CMDS = {"install", "add", "i"}
_PKG_REMOVE_CMDS  = {"remove", "uninstall", "purge", "erase", "delete", "rm"}
_PKG_UPDATE_CMDS  = {"update", "upgrade", "dist-upgrade"}


def _map_package(parts: list[str]) -> Optional[list[dict]]:
    binary = parts[0].split("/")[-1]
    module = _PKG_MANAGERS.get(binary)
    if not module:
        return None

    subcommand = parts[1].lower() if len(parts) > 1 else ""
    packages   = [p for p in parts[2:] if not p.startswith("-")]

    state = None
    if subcommand in _PKG_INSTALL_CMDS:
        state = "present"
    elif subcommand in _PKG_REMOVE_CMDS:
        state = "absent"
    elif subcommand in _PKG_UPDATE_CMDS:
        state = "latest"

    if state is None:
        return None

    if not packages and state != "latest":
        return None

    # apt / yum / dnf / zypper
    if module in ("apt", "yum", "dnf", "zypper"):
        if state == "latest" and not packages:
            return [{
                "name":    f"Update all packages ({module})",
                "ansible.builtin.package": {
                    "name":  "*",
                    "state": "latest",
                },
            }]
        return [{
            "name":    f"{'Install' if state=='present' else 'Remove'} {', '.join(packages)}",
            "ansible.builtin.package": {
                "name":  packages if len(packages) > 1 else packages[0],
                "state": state,
            },
        }]

    # pip
    if module == "pip":
        tasks = []
        for pkg in packages:
            tasks.append({
                "name": f"Install Python package: {pkg}",
                "ansible.builtin.pip": {
                    "name":  pkg,
                    "state": state,
                },
            })
        return tasks or None

    # npm
    if module == "npm":
        pkg = packages[0] if packages else None
        global_flag = "--global" in parts or "-g" in parts
        if pkg:
            return [{
                "name": f"Install npm package: {pkg}",
                "community.general.npm": {
                    "name":   pkg,
                    "global": global_flag,
                    "state":  state,
                },
            }]

    return None


# ══════════════════════════════════════════════════════════════════════════════
# systemctl / service
# ══════════════════════════════════════════════════════════════════════════════

_SYSTEMCTL_STATE = {
    "start":   "started",
    "stop":    "stopped",
    "restart": "restarted",
    "reload":  "reloaded",
}

_SYSTEMCTL_ENABLED = {
    "enable":  True,
    "disable": False,
}


def _map_systemctl(parts: list[str]) -> Optional[list[dict]]:
    if parts[0].split("/")[-1] not in ("systemctl", "service"):
        return None

    # strip flags to find positional args cleanly
    positional = [p for p in parts[1:] if not p.startswith("-")]
    subcommand = positional[0] if positional else ""
    service    = positional[1] if len(positional) > 1 else ""

    if not service:
        return None

    # Remove .service suffix for cleaner task names
    svc_clean = service.replace(".service", "")
    now       = "--now" in parts

    tasks = []

    if subcommand in _SYSTEMCTL_STATE:
        tasks.append({
            "name": f"Ensure {svc_clean} is {_SYSTEMCTL_STATE[subcommand]}",
            "ansible.builtin.service": {
                "name":  service,
                "state": _SYSTEMCTL_STATE[subcommand],
            },
        })

    elif subcommand in _SYSTEMCTL_ENABLED:
        enabled = _SYSTEMCTL_ENABLED[subcommand]
        if now and enabled:
            tasks.append({
                "name": f"Enable and start {svc_clean}",
                "ansible.builtin.service": {
                    "name":    service,
                    "state":   "started",
                    "enabled": True,
                },
            })
        else:
            tasks.append({
                "name": f"{'Enable' if enabled else 'Disable'} {svc_clean}",
                "ansible.builtin.service": {
                    "name":    service,
                    "enabled": enabled,
                },
            })

    elif subcommand == "kill":
        tasks.append({
            "name": f"Send signal to {svc_clean}",
            "ansible.builtin.service": {
                "name":  service,
                "state": "stopped",
            },
        })

    return tasks or None


# ══════════════════════════════════════════════════════════════════════════════
# File operations
# ══════════════════════════════════════════════════════════════════════════════

def _map_mkdir(parts: list[str]) -> Optional[list[dict]]:
    if parts[0].split("/")[-1] != "mkdir":
        return None
    recursive = "-p" in parts or "--parents" in parts
    dirs = [p for p in parts[1:] if not p.startswith("-")]
    tasks = []
    for d in dirs:
        tasks.append({
            "name": f"Create directory: {d}",
            "ansible.builtin.file": {
                "path":  d,
                "state": "directory",
                "recurse": True if recursive else None,
            },
        })
        # Remove None values
        tasks[-1]["ansible.builtin.file"] = {
            k: v for k, v in tasks[-1]["ansible.builtin.file"].items()
            if v is not None
        }
    return tasks or None


def _map_chmod(parts: list[str]) -> Optional[list[dict]]:
    if parts[0].split("/")[-1] != "chmod":
        return None
    recursive = "-R" in parts or "--recursive" in parts
    positional = [p for p in parts[1:] if not p.startswith("-")]
    if len(positional) < 2:
        return None
    mode, path = positional[0], positional[1]
    task = {
        "name": f"Set permissions {mode} on {path}",
        "ansible.builtin.file": {
            "path": path,
            "mode": f"0{mode}" if re.match(r"^[0-7]{3,4}$", mode) else mode,
        },
    }
    if recursive:
        task["ansible.builtin.file"]["recurse"] = True
    return [task]


def _map_chown(parts: list[str]) -> Optional[list[dict]]:
    if parts[0].split("/")[-1] != "chown":
        return None
    recursive = "-R" in parts or "--recursive" in parts
    positional = [p for p in parts[1:] if not p.startswith("-")]
    if len(positional) < 2:
        return None
    owner_group, path = positional[0], positional[1]
    if ":" in owner_group:
        owner, group = owner_group.split(":", 1)
    else:
        owner, group = owner_group, None
    task: dict = {
        "name": f"Set ownership of {path}",
        "ansible.builtin.file": {
            "path":  path,
            "owner": owner or None,
            "group": group or None,
        },
    }
    # Remove None values
    task["ansible.builtin.file"] = {k: v for k, v in task["ansible.builtin.file"].items() if v}
    if recursive:
        task["ansible.builtin.file"]["recurse"] = True
    return [task]


def _map_cp(parts: list[str]) -> Optional[list[dict]]:
    if parts[0].split("/")[-1] != "cp":
        return None
    positional = [p for p in parts[1:] if not p.startswith("-")]
    if len(positional) < 2:
        return None
    src, dest = positional[0], positional[1]
    return [{
        "name": f"Copy {src} to {dest}",
        "ansible.builtin.copy": {
            "src":  src,
            "dest": dest,
        },
    }]


def _map_ln(parts: list[str]) -> Optional[list[dict]]:
    if parts[0].split("/")[-1] != "ln":
        return None
    symbolic = "-s" in parts or "--symbolic" in parts
    positional = [p for p in parts[1:] if not p.startswith("-")]
    if len(positional) < 2:
        return None
    src, dest = positional[0], positional[1]
    return [{
        "name": f"Create {'symbolic' if symbolic else 'hard'} link {dest} → {src}",
        "ansible.builtin.file": {
            "src":   src,
            "dest":  dest,
            "state": "link" if symbolic else "hard",
        },
    }]


def _map_rm(parts: list[str]) -> Optional[list[dict]]:
    if parts[0].split("/")[-1] not in ("rm", "rmdir"):
        return None
    recursive = any(
        "r" in p.lstrip("-") or "R" in p.lstrip("-")
        for p in parts if p.startswith("-")
    )
    paths = [p for p in parts[1:] if not p.startswith("-")]
    tasks = []
    for path in paths:
        tasks.append({
            "name": f"Remove {path}",
            "ansible.builtin.file": {
                "path":  path,
                "state": "absent",
            },
        })
    return tasks or None


def _map_touch(parts: list[str]) -> Optional[list[dict]]:
    if parts[0].split("/")[-1] != "touch":
        return None
    paths = [p for p in parts[1:] if not p.startswith("-")]
    return [{
        "name":  f"Ensure file exists: {p}",
        "ansible.builtin.file": {"path": p, "state": "touch"},
    } for p in paths] or None


# ══════════════════════════════════════════════════════════════════════════════
# User / group management
# ══════════════════════════════════════════════════════════════════════════════

def _map_useradd(parts: list[str]) -> Optional[list[dict]]:
    binary = parts[0].split("/")[-1]
    if binary not in ("useradd", "adduser", "usermod"):
        return None

    username = parts[-1] if not parts[-1].startswith("-") else None
    if not username:
        return None

    task: dict = {
        "name": f"{'Modify' if binary == 'usermod' else 'Create'} user: {username}",
        "ansible.builtin.user": {"name": username},
    }

    for i, p in enumerate(parts):
        if p in ("-s", "--shell") and i + 1 < len(parts):
            task["ansible.builtin.user"]["shell"] = parts[i + 1]
        if p in ("-d", "--home", "--home-dir") and i + 1 < len(parts):
            task["ansible.builtin.user"]["home"] = parts[i + 1]
        if p in ("-G", "--groups") and i + 1 < len(parts):
            task["ansible.builtin.user"]["groups"] = parts[i + 1].split(",")
        if p in ("-c", "--comment", "--gecos") and i + 1 < len(parts):
            task["ansible.builtin.user"]["comment"] = parts[i + 1]
        if p in ("-m", "--create-home"):
            task["ansible.builtin.user"]["create_home"] = True
        if p in ("-r", "--system"):
            task["ansible.builtin.user"]["system"] = True

    if binary == "usermod":
        task["ansible.builtin.user"]["state"] = "present"

    return [task]


def _map_groupadd(parts: list[str]) -> Optional[list[dict]]:
    binary = parts[0].split("/")[-1]
    if binary not in ("groupadd", "addgroup", "groupmod"):
        return None
    group = parts[-1] if not parts[-1].startswith("-") else None
    if not group:
        return None
    return [{
        "name": f"Create group: {group}",
        "ansible.builtin.group": {"name": group, "state": "present"},
    }]


def _map_passwd(parts: list[str]) -> Optional[list[dict]]:
    binary = parts[0].split("/")[-1]
    if binary not in ("passwd", "chpasswd"):
        return None
    return [{
        "name": "# NOTE: Password change detected — use ansible.builtin.user with password hash",
        "ansible.builtin.user": {
            "name":     parts[1] if len(parts) > 1 else "USERNAME",
            "password": "{{ USER_PASSWORD_HASH | password_hash('sha512') }}",
            "update_password": "always",
        },
    }]


# ══════════════════════════════════════════════════════════════════════════════
# git
# ══════════════════════════════════════════════════════════════════════════════

def _map_git(parts: list[str]) -> Optional[list[dict]]:
    if parts[0].split("/")[-1] != "git":
        return None
    subcommand = parts[1] if len(parts) > 1 else ""

    if subcommand == "clone":
        positional = [p for p in parts[2:] if not p.startswith("-")]
        repo = positional[0] if positional else "REPO_URL"
        dest = positional[1] if len(positional) > 1 else None

        task: dict = {
            "name": f"Clone {repo}",
            "ansible.builtin.git": {
                "repo": repo,
                "dest": dest or f"/opt/{repo.split('/')[-1].replace('.git','')}",
            },
        }

        # Branch / tag
        for i, p in enumerate(parts):
            if p in ("-b", "--branch") and i + 1 < len(parts):
                task["ansible.builtin.git"]["version"] = parts[i + 1]

        return [task]

    if subcommand == "checkout":
        branch = next((p for p in parts[2:] if not p.startswith("-")), None)
        if branch:
            return [{
                "name": f"# Git checkout: use ansible.builtin.git with version: {branch}",
                "ansible.builtin.git": {
                    "repo":    "{{ REPO_URL }}",
                    "dest":    "{{ REPO_DEST }}",
                    "version": branch,
                },
            }]

    return None


# ══════════════════════════════════════════════════════════════════════════════
# Network / firewall
# ══════════════════════════════════════════════════════════════════════════════

def _map_ufw(parts: list[str]) -> Optional[list[dict]]:
    if parts[0].split("/")[-1] != "ufw":
        return None

    if len(parts) < 2:
        return None

    subcommand = parts[1]

    if subcommand in ("enable", "disable"):
        return [{
            "name": f"{'Enable' if subcommand == 'enable' else 'Disable'} UFW",
            "community.general.ufw": {"state": subcommand + "d"},
        }]

    if subcommand == "default":
        # ufw default deny incoming / ufw default allow outgoing
        policy    = parts[2] if len(parts) > 2 else "deny"
        direction = parts[3] if len(parts) > 3 else "incoming"
        return [{
            "name": f"UFW default {policy} {direction}",
            "community.general.ufw": {
                "default": policy,
                "direction": direction,
            },
        }]

    if subcommand in ("allow", "deny", "reject", "limit"):
        rule: dict = {"rule": subcommand}
        positional = [p for p in parts[2:] if not p.startswith("-")]

        for i, p in enumerate(parts):
            if p == "--proto" and i + 1 < len(parts):
                rule["proto"] = parts[i + 1]
            if p in ("from",) and i + 1 < len(parts):
                rule["from_ip"] = parts[i + 1]
            if p in ("to",) and i + 1 < len(parts):
                rule["to_ip"] = parts[i + 1]
            if p == "port" and i + 1 < len(parts):
                rule["to_port"] = parts[i + 1]

        if positional and "to_port" not in rule:
            # "ufw allow 22" or "ufw allow 22/tcp"
            port_proto = positional[0]
            if "/" in port_proto:
                rule["to_port"], rule["proto"] = port_proto.split("/", 1)
            else:
                rule["to_port"] = port_proto

        return [{
            "name": f"UFW {subcommand} {' '.join(positional)}",
            "community.general.ufw": rule,
        }]

    return None


def _map_iptables(parts: list[str]) -> Optional[list[dict]]:
    if parts[0].split("/")[-1] not in ("iptables", "ip6tables"):
        return None
    return [{
        "name": f"# iptables rule: {' '.join(parts)}",
        "ansible.builtin.iptables": {
            "# NOTE": "Map this iptables rule manually to ansible.builtin.iptables parameters",
            "raw_command": " ".join(parts),
        },
    }]


# ══════════════════════════════════════════════════════════════════════════════
# curl / wget downloads
# ══════════════════════════════════════════════════════════════════════════════

def _map_download(parts: list[str]) -> Optional[list[dict]]:
    binary = parts[0].split("/")[-1]
    if binary not in ("curl", "wget"):
        return None

    # curl -I / --head / -s (silent inspect) are read-only — skip
    if binary == "curl":
        flags = set()
        for p in parts[1:]:
            if p.startswith("--"):
                flags.add(p.lstrip("-"))
            elif p.startswith("-"):
                for c in p[1:]:
                    flags.add(c)
        if flags & {"I", "head", "s", "v", "V"} and not flags & {"o", "O", "output"}:
            return None   # inspection-only curl

    url  = None
    dest = None

    if binary == "curl":
        for i, p in enumerate(parts):
            if p in ("-o", "--output") and i + 1 < len(parts):
                dest = parts[i + 1]
            if not p.startswith("-") and p.startswith("http"):
                url = p
        if not url:
            return None
        return [{
            "name": f"Download {url}",
            "ansible.builtin.get_url": {
                "url":  url,
                "dest": dest or f"/tmp/{url.split('/')[-1] or 'download'}",
            },
        }]

    if binary == "wget":
        for i, p in enumerate(parts):
            if p in ("-O", "--output-document") and i + 1 < len(parts):
                dest = parts[i + 1]
            if p in ("-P", "--directory-prefix") and i + 1 < len(parts):
                dest = parts[i + 1]
            if not p.startswith("-") and p.startswith("http"):
                url = p
        if not url:
            return None
        return [{
            "name": f"Download {url}",
            "ansible.builtin.get_url": {
                "url":  url,
                "dest": dest or f"/tmp/{url.split('/')[-1] or 'download'}",
            },
        }]

    return None


# ══════════════════════════════════════════════════════════════════════════════
# cron
# ══════════════════════════════════════════════════════════════════════════════

def _map_cron(parts: list[str]) -> Optional[list[dict]]:
    """Detect: echo "*/5 * * * * command" | crontab -"""
    if parts[0].split("/")[-1] not in ("crontab",):
        return None
    return [{
        "name": "# crontab detected — map to ansible.builtin.cron",
        "ansible.builtin.cron": {
            "name":    "Cron job from replay",
            "minute":  "*",
            "hour":    "*",
            "job":     "COMMAND",
            "# NOTE":  "Extract schedule and command from the actual crontab entry",
        },
    }]


# ══════════════════════════════════════════════════════════════════════════════
# sysctl
# ══════════════════════════════════════════════════════════════════════════════

def _map_sysctl(parts: list[str]) -> Optional[list[dict]]:
    if parts[0].split("/")[-1] != "sysctl":
        return None
    for i, p in enumerate(parts):
        if p == "-w" and i + 1 < len(parts):
            kv = parts[i + 1]
            if "=" in kv:
                key, value = kv.split("=", 1)
                return [{
                    "name": f"Set sysctl {key} = {value}",
                    "ansible.posix.sysctl": {
                        "name":   key,
                        "value":  value,
                        "state":  "present",
                        "reload": True,
                    },
                }]
    return None


# ══════════════════════════════════════════════════════════════════════════════
# Shell script lines that write to files (echo >> / tee)
# ══════════════════════════════════════════════════════════════════════════════

def _map_lineinfile(raw: str) -> Optional[list[dict]]:
    """
    Detect patterns like:
      echo "some text" >> /etc/file
      echo "some text" > /etc/file
    """
    m = re.match(r'echo\s+["\']?(.*?)["\']?\s*(>>?)\s*(\S+)', raw, re.I)
    if not m:
        return None
    content, op, path = m.group(1), m.group(2), m.group(3)

    if op == ">>":
        return [{
            "name": f"Add line to {path}",
            "ansible.builtin.lineinfile": {
                "path":  path,
                "line":  content,
                "state": "present",
            },
        }]
    else:
        return [{
            "name": f"Set content of {path}",
            "ansible.builtin.copy": {
                "dest":    path,
                "content": content + "\n",
            },
        }]


# ══════════════════════════════════════════════════════════════════════════════
# sed
# ══════════════════════════════════════════════════════════════════════════════

def _map_sed(parts: list[str]) -> Optional[list[dict]]:
    if parts[0].split("/")[-1] != "sed":
        return None

    # ── Strategy: reconstruct the raw command and use regex ──────────────────
    # shlex.split breaks `sed -i s/foo bar/baz qux/ file` into garbage.
    # Re-join and extract with a pattern instead.
    raw = " ".join(parts)

    # Match: sed [-i['']] [-e] s<SEP>find<SEP>replace<SEP>[flags] [file]
    # Handles: s/x/y/, s|x|y|, s,x,y,  with or without quotes
    m = re.search(
        r"""s([/|,])(.*?)\1(.*?)\1[gip2-9]*\s+(\S+)""",
        raw
    )
    if m:
        find    = m.group(2)
        replace = m.group(3)
        path    = m.group(4)
        if find and path:
            return [{
                "name": f"Replace in {path}: '{find}' → '{replace}'",
                "ansible.builtin.replace": {
                    "path":    path,
                    "regexp":  find,
                    "replace": replace,
                },
            }]

    # ── Fallback: shlex-based parse (works when expression is quoted) ─────────
    expr = None
    path = None
    i    = 1
    while i < len(parts):
        p = parts[i]
        if p in ("-n", "-r", "-E"):
            i += 1; continue
        if p.startswith("-i"):
            i += 1
            if i < len(parts) and parts[i] in ("''", '""', ""):
                i += 1
            continue
        if p == "-e":
            i += 1
            if i < len(parts):
                expr = parts[i]
            i += 1; continue
        if p.startswith("-"):
            i += 1; continue
        if expr is None and len(p) > 2 and p[0] == "s" and p[1] in "/|,":
            expr = p
        elif expr is not None and path is None:
            path = p
        i += 1

    if expr and path:
        sep = expr[1]
        sub_parts = expr.split(sep)
        if len(sub_parts) >= 3:
            find, replace = sub_parts[1], sub_parts[2]
            return [{
                "name": f"Replace in {path}: '{find}' → '{replace}'",
                "ansible.builtin.replace": {
                    "path":    path,
                    "regexp":  find,
                    "replace": replace,
                },
            }]
    return None


# ══════════════════════════════════════════════════════════════════════════════
# Public dispatcher
# ══════════════════════════════════════════════════════════════════════════════

_MAPPERS = [
    _map_package,
    _map_systemctl,
    _map_mkdir,
    _map_chmod,
    _map_chown,
    _map_cp,
    _map_ln,
    _map_rm,
    _map_touch,
    _map_useradd,
    _map_groupadd,
    _map_passwd,
    _map_git,
    _map_ufw,
    _map_iptables,
    _map_download,
    _map_cron,
    _map_sysctl,
    _map_sed,
]


def map_command(raw: str) -> Optional[list[dict]]:
    """
    Try every mapper. Return the first match.
    Raw-string matchers run first.
    """
    raw = raw.strip()
    if not raw or raw.startswith("#"):
        return None

    # Raw string mappers (no shlex split needed)
    for fn in (_map_lineinfile,):
        result = fn(raw)
        if result:
            return result

    try:
        parts = shlex.split(raw)
    except ValueError:
        parts = raw.split()

    if not parts:
        return None

    # Strip sudo
    if parts[0] in ("sudo", "env"):
        parts = parts[1:]

    for fn in _MAPPERS:
        try:
            result = fn(parts)
            if result:
                return result
        except (IndexError, KeyError):
            continue

    return None


def map_comment(raw: str) -> dict:
    """Return a commented-out task for unmapped commands."""
    return {
        "name": f"# MANUAL: {raw[:100]}",
        "ansible.builtin.shell": {
            "cmd": raw,
            "# NOTE": "Replay could not map this to an idempotent module. Review manually.",
        },
    }


# ══════════════════════════════════════════════════════════════════════════════
# snap
# ══════════════════════════════════════════════════════════════════════════════

def _map_snap(parts):
    binary = parts[0].split("/")[-1]
    if binary != "snap":
        return None
    sub = parts[1] if len(parts) > 1 else ""
    pkgs = [p for p in parts[2:] if not p.startswith("-")]
    if sub == "install" and pkgs:
        classic = "--classic" in parts
        tasks = []
        for pkg in pkgs:
            t = {"name": f"Install snap package: {pkg}",
                 "community.general.snap": {"name": pkg, "state": "present"}}
            if classic:
                t["community.general.snap"]["classic"] = True
            tasks.append(t)
        return tasks
    if sub == "remove" and pkgs:
        return [{"name": f"Remove snap: {p}",
                 "community.general.snap": {"name": p, "state": "absent"}} for p in pkgs]
    return None


# ══════════════════════════════════════════════════════════════════════════════
# podman
# ══════════════════════════════════════════════════════════════════════════════

def _map_podman(parts):
    binary = parts[0].split("/")[-1]
    if binary != "podman":
        return None
    sub = parts[1] if len(parts) > 1 else ""
    if sub == "run":
        name = None
        for i, p in enumerate(parts):
            if p in ("--name", "-n") and i + 1 < len(parts):
                name = parts[i + 1]
        image = next((p for p in parts[2:] if not p.startswith("-") and
                      ("/" in p or ":" in p or re.match(r'^[a-z][a-z0-9_-]+$', p))), "IMAGE")
        return [{"name": f"Run podman container: {name or image}",
                 "containers.podman.podman_container": {
                     "name": name or re.sub(r"[^a-zA-Z0-9_]", "_", image.split("/")[-1]),
                     "image": image, "state": "started"}}]
    if sub in ("start", "stop", "restart"):
        target = next((p for p in parts[2:] if not p.startswith("-")), "CONTAINER")
        states = {"start": "started", "stop": "stopped", "restart": "started"}
        return [{"name": f"Podman {sub} {target}",
                 "containers.podman.podman_container": {"name": target, "state": states[sub]}}]
    return None


# ══════════════════════════════════════════════════════════════════════════════
# firewall-cmd (firewalld)
# ══════════════════════════════════════════════════════════════════════════════

def _map_firewalld(parts):
    binary = parts[0].split("/")[-1]
    if binary != "firewall-cmd":
        return None
    permanent = "--permanent" in parts
    zone = next((p.split("=",1)[1] for p in parts if p.startswith("--zone=")), None)
    service = next((p.split("=",1)[1] for p in parts if "--add-service=" in p or "--remove-service=" in p), None)
    port    = next((p.split("=",1)[1] for p in parts if "--add-port=" in p or "--remove-port=" in p), None)
    state   = "disabled" if any("--remove" in p for p in parts) else "enabled"
    if service:
        t = {"name": f"firewalld {state} service {service}",
             "ansible.posix.firewalld": {"service": service, "state": state,
                                          "permanent": permanent, "immediate": True}}
        if zone: t["ansible.posix.firewalld"]["zone"] = zone
        return [t]
    if port:
        proto = "tcp"
        if "/" in port:
            port, proto = port.split("/", 1)
        t = {"name": f"firewalld {state} port {port}/{proto}",
             "ansible.posix.firewalld": {"port": f"{port}/{proto}", "state": state,
                                          "permanent": permanent, "immediate": True}}
        if zone: t["ansible.posix.firewalld"]["zone"] = zone
        return [t]
    if "--reload" in parts:
        return [{"name": "Reload firewalld",
                 "ansible.builtin.service": {"name": "firewalld", "state": "reloaded"}}]
    return None


# ══════════════════════════════════════════════════════════════════════════════
# mount
# ══════════════════════════════════════════════════════════════════════════════

def _map_mount(parts):
    binary = parts[0].split("/")[-1]
    if binary != "mount":
        return None
    positional = [p for p in parts[1:] if not p.startswith("-")]
    if len(positional) < 2:
        return None
    src, dest = positional[0], positional[1]
    fstype = opts = None
    for i, p in enumerate(parts):
        if p in ("-t", "--types") and i+1 < len(parts): fstype = parts[i+1]
        if p in ("-o", "--options") and i+1 < len(parts): opts = parts[i+1]
    t = {"name": f"Mount {src} at {dest}",
         "ansible.posix.mount": {"src": src, "path": dest,
                                  "state": "mounted", "opts": opts or "defaults"}}
    if fstype: t["ansible.posix.mount"]["fstype"] = fstype
    return [t]


# Register new mappers - extend the list defined above
_MAPPERS.extend([_map_snap, _map_podman, _map_firewalld, _map_mount])
