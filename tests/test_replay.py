"""
tests/test_replay.py — full test suite for replay mappers and generator
Run with: python -m pytest tests/ -v
"""
import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest
from replay.mappers import map_command
from replay.session import Session, CapturedCommand
from replay.generator import generate, summary, _should_skip, _is_interesting


# ── helper ────────────────────────────────────────────────────────────────────
def module_of(result):
    """Return the Ansible module name of the first task."""
    if not result:
        return None
    task = result[0]
    keys = [k for k in task if k != "name"]
    return keys[0] if keys else None


# ══════════════════════════════════════════════════════════════════════════════
# MAPPERS — package managers
# ══════════════════════════════════════════════════════════════════════════════

class TestPackageMappers:

    def test_apt_install_single(self):
        r = map_command("apt-get install -y nginx")
        assert module_of(r) == "ansible.builtin.package"
        assert r[0]["ansible.builtin.package"]["state"] == "present"
        assert r[0]["ansible.builtin.package"]["name"] == "nginx"

    def test_apt_install_multiple(self):
        r = map_command("apt-get install -y nginx git curl vim")
        pkgs = r[0]["ansible.builtin.package"]["name"]
        assert isinstance(pkgs, list)
        assert "nginx" in pkgs
        assert "git" in pkgs

    def test_apt_remove(self):
        r = map_command("apt-get remove -y nginx")
        assert r[0]["ansible.builtin.package"]["state"] == "absent"

    def test_apt_update(self):
        r = map_command("apt-get update")
        assert r[0]["ansible.builtin.package"]["state"] == "latest"

    def test_yum_install(self):
        r = map_command("yum install -y httpd")
        assert module_of(r) == "ansible.builtin.package"
        assert "httpd" in str(r[0]["ansible.builtin.package"]["name"])

    def test_dnf_install(self):
        r = map_command("dnf install -y firewalld")
        assert module_of(r) == "ansible.builtin.package"

    def test_pip_install(self):
        r = map_command("pip3 install flask gunicorn")
        assert module_of(r) == "ansible.builtin.pip"
        # Multiple pip packages → multiple tasks
        assert len(r) == 2

    def test_pip_single(self):
        r = map_command("pip install django")
        assert r[0]["ansible.builtin.pip"]["name"] == "django"

    def test_npm_global(self):
        r = map_command("npm install -g pm2")
        assert module_of(r) == "community.general.npm"
        assert r[0]["community.general.npm"]["global"] is True

    def test_unknown_package_manager_returns_none(self):
        assert map_command("brew install wget") is None  # homebrew not fully implemented


# ══════════════════════════════════════════════════════════════════════════════
# MAPPERS — systemctl
# ══════════════════════════════════════════════════════════════════════════════

class TestSystemctlMapper:

    def test_start(self):
        r = map_command("systemctl start nginx")
        assert r[0]["ansible.builtin.service"]["state"] == "started"
        assert r[0]["ansible.builtin.service"]["name"] == "nginx"

    def test_stop(self):
        r = map_command("systemctl stop postgresql")
        assert r[0]["ansible.builtin.service"]["state"] == "stopped"

    def test_restart(self):
        r = map_command("systemctl restart docker")
        assert r[0]["ansible.builtin.service"]["state"] == "restarted"

    def test_enable(self):
        r = map_command("systemctl enable nginx")
        assert r[0]["ansible.builtin.service"]["enabled"] is True

    def test_disable(self):
        r = map_command("systemctl disable nginx")
        assert r[0]["ansible.builtin.service"]["enabled"] is False

    def test_enable_now(self):
        r = map_command("systemctl enable --now docker")
        svc = r[0]["ansible.builtin.service"]
        assert svc.get("enabled") is True
        assert svc.get("state") == "started"

    def test_status_returns_none(self):
        assert map_command("systemctl status nginx") is None


# ══════════════════════════════════════════════════════════════════════════════
# MAPPERS — file operations
# ══════════════════════════════════════════════════════════════════════════════

class TestFileMappers:

    def test_mkdir(self):
        r = map_command("mkdir /opt/myapp")
        assert module_of(r) == "ansible.builtin.file"
        assert r[0]["ansible.builtin.file"]["state"] == "directory"

    def test_mkdir_p(self):
        r = map_command("mkdir -p /opt/myapp/config")
        assert r[0]["ansible.builtin.file"]["recurse"] is True

    def test_chmod(self):
        r = map_command("chmod 755 /opt/myapp")
        assert r[0]["ansible.builtin.file"]["mode"] == "0755"

    def test_chown(self):
        r = map_command("chown deploy:deploy /opt/myapp")
        f = r[0]["ansible.builtin.file"]
        assert f["owner"] == "deploy"
        assert f["group"] == "deploy"

    def test_chown_recursive(self):
        r = map_command("chown -R app:app /var/log/myapp")
        assert r[0]["ansible.builtin.file"].get("recurse") is True

    def test_cp(self):
        r = map_command("cp /tmp/nginx.conf /etc/nginx/nginx.conf")
        assert module_of(r) == "ansible.builtin.copy"
        assert r[0]["ansible.builtin.copy"]["src"]  == "/tmp/nginx.conf"
        assert r[0]["ansible.builtin.copy"]["dest"] == "/etc/nginx/nginx.conf"

    def test_ln_s(self):
        r = map_command("ln -s /opt/app/current /opt/app/live")
        assert r[0]["ansible.builtin.file"]["state"] == "link"

    def test_rm(self):
        r = map_command("rm -rf /tmp/old")
        assert r[0]["ansible.builtin.file"]["state"] == "absent"

    def test_touch(self):
        r = map_command("touch /var/log/myapp.log")
        assert r[0]["ansible.builtin.file"]["state"] == "touch"


# ══════════════════════════════════════════════════════════════════════════════
# MAPPERS — users / groups
# ══════════════════════════════════════════════════════════════════════════════

class TestUserMappers:

    def test_useradd_basic(self):
        r = map_command("useradd deploy")
        assert module_of(r) == "ansible.builtin.user"
        assert r[0]["ansible.builtin.user"]["name"] == "deploy"

    def test_useradd_with_shell_and_groups(self):
        r = map_command("useradd -m -s /bin/bash -G sudo,docker deploy")
        u = r[0]["ansible.builtin.user"]
        assert u["shell"] == "/bin/bash"
        assert "sudo" in u["groups"]

    def test_groupadd(self):
        r = map_command("groupadd devteam")
        assert module_of(r) == "ansible.builtin.group"
        assert r[0]["ansible.builtin.group"]["name"] == "devteam"

    def test_passwd_prompts_hash_note(self):
        r = map_command("passwd deploy")
        assert "password_hash" in str(r[0])


# ══════════════════════════════════════════════════════════════════════════════
# MAPPERS — git / downloads
# ══════════════════════════════════════════════════════════════════════════════

class TestGitDownloadMappers:

    def test_git_clone(self):
        r = map_command("git clone https://github.com/myorg/app.git /opt/app")
        assert module_of(r) == "ansible.builtin.git"
        assert r[0]["ansible.builtin.git"]["repo"] == "https://github.com/myorg/app.git"
        assert r[0]["ansible.builtin.git"]["dest"] == "/opt/app"

    def test_git_clone_branch(self):
        r = map_command("git clone -b main https://github.com/myorg/app.git /opt/app")
        assert r[0]["ansible.builtin.git"]["version"] == "main"

    def test_curl_download(self):
        r = map_command("curl -o /tmp/install.sh https://example.com/install.sh")
        assert module_of(r) == "ansible.builtin.get_url"
        assert r[0]["ansible.builtin.get_url"]["url"] == "https://example.com/install.sh"
        assert r[0]["ansible.builtin.get_url"]["dest"] == "/tmp/install.sh"

    def test_wget_download(self):
        r = map_command("wget -O /tmp/app.tar.gz https://example.com/app.tar.gz")
        assert module_of(r) == "ansible.builtin.get_url"

    def test_curl_head_returns_none(self):
        assert map_command("curl -I https://example.com") is None


# ══════════════════════════════════════════════════════════════════════════════
# MAPPERS — network / firewall
# ══════════════════════════════════════════════════════════════════════════════

class TestNetworkMappers:

    def test_ufw_allow_port(self):
        r = map_command("ufw allow 22")
        assert module_of(r) == "community.general.ufw"
        assert r[0]["community.general.ufw"]["to_port"] == "22"
        assert r[0]["community.general.ufw"]["rule"] == "allow"

    def test_ufw_allow_port_proto(self):
        r = map_command("ufw allow 443/tcp")
        ufw = r[0]["community.general.ufw"]
        assert ufw["to_port"] == "443"
        assert ufw["proto"]   == "tcp"

    def test_ufw_enable(self):
        r = map_command("ufw enable")
        assert r[0]["community.general.ufw"]["state"] == "enabled"

    def test_ufw_default_deny(self):
        r = map_command("ufw default deny incoming")
        assert r[0]["community.general.ufw"]["default"] == "deny"

    def test_sysctl(self):
        r = map_command("sysctl -w net.ipv4.ip_forward=1")
        assert module_of(r) == "ansible.posix.sysctl"
        assert r[0]["ansible.posix.sysctl"]["name"]  == "net.ipv4.ip_forward"
        assert r[0]["ansible.posix.sysctl"]["value"] == "1"


# ══════════════════════════════════════════════════════════════════════════════
# MAPPERS — sed / echo / lineinfile
# ══════════════════════════════════════════════════════════════════════════════

class TestTextMappers:

    def test_echo_append(self):
        r = map_command('echo "vm.swappiness=10" >> /etc/sysctl.conf')
        assert module_of(r) == "ansible.builtin.lineinfile"
        assert r[0]["ansible.builtin.lineinfile"]["path"] == "/etc/sysctl.conf"

    def test_echo_overwrite(self):
        r = map_command('echo "hello" > /tmp/test.txt')
        assert module_of(r) == "ansible.builtin.copy"

    def test_sed_replace(self):
        r = map_command("sed -i s/PermitRootLogin yes/PermitRootLogin no/ /etc/ssh/sshd_config")
        assert module_of(r) == "ansible.builtin.replace"
        assert r[0]["ansible.builtin.replace"]["path"] == "/etc/ssh/sshd_config"

    def test_sed_with_e_flag(self):
        r = map_command("sed -e s/foo/bar/ /etc/myconfig")
        assert module_of(r) == "ansible.builtin.replace"


# ══════════════════════════════════════════════════════════════════════════════
# GENERATOR — skip / interesting classification
# ══════════════════════════════════════════════════════════════════════════════

class TestGeneratorFilters:

    def test_ls_is_skipped(self):
        assert _should_skip("ls -la") is True

    def test_cat_is_skipped(self):
        assert _should_skip("cat /etc/hosts") is True

    def test_exit_is_skipped(self):
        assert _should_skip("exit") is True

    def test_cd_is_skipped(self):
        assert _should_skip("cd /opt/myapp") is True

    def test_apt_is_interesting(self):
        assert _is_interesting("apt-get install -y nginx") is True

    def test_systemctl_is_interesting(self):
        assert _is_interesting("systemctl start nginx") is True

    def test_curl_inspect_is_skipped(self):
        assert _should_skip("curl -I https://example.com") is True


# ══════════════════════════════════════════════════════════════════════════════
# GENERATOR — full playbook output
# ══════════════════════════════════════════════════════════════════════════════

class TestGenerator:

    def _make_session(self, commands):
        return Session(
            host="test.example.com",
            user="admin",
            commands=[CapturedCommand(raw=c) for c in commands],
        )

    def test_playbook_is_valid_yaml(self):
        import yaml
        session  = self._make_session(["apt-get install -y nginx", "systemctl start nginx"])
        playbook = generate(session)
        # strip header comments
        yml_part = "\n".join(l for l in playbook.splitlines() if not l.startswith("#"))
        parsed   = yaml.safe_load(yml_part)
        assert isinstance(parsed, list)
        assert parsed[0]["hosts"] == "all"
        assert parsed[0]["become"] is True

    def test_playbook_contains_tasks(self):
        session  = self._make_session(["apt-get install -y nginx", "systemctl start nginx"])
        playbook = generate(session)
        assert "ansible.builtin.package" in playbook
        assert "ansible.builtin.service" in playbook

    def test_read_only_commands_excluded(self):
        session  = self._make_session(["ls -la", "cat /etc/os-release", "whoami"])
        playbook = generate(session)
        import yaml
        yml_part = "\n".join(l for l in playbook.splitlines() if not l.startswith("#"))
        parsed   = yaml.safe_load(yml_part)
        tasks    = parsed[0].get("tasks", [])
        assert len(tasks) == 0

    def test_dedup_removes_duplicate_tasks(self):
        session = self._make_session([
            "systemctl start nginx",
            "systemctl start nginx",
            "systemctl start nginx",
        ])
        playbook = generate(session, dedup=True)
        assert playbook.count("Ensure nginx is started") == 1

    def test_no_dedup_keeps_duplicates(self):
        session = self._make_session([
            "systemctl start nginx",
            "systemctl start nginx",
        ])
        playbook = generate(session, dedup=False)
        assert playbook.count("Ensure nginx is started") == 2

    def test_sort_puts_packages_before_services(self):
        session = self._make_session([
            "systemctl start nginx",        # should end up AFTER install
            "apt-get install -y nginx",
        ])
        playbook = generate(session, sort=True)
        pkg_pos = playbook.find("ansible.builtin.package")
        svc_pos = playbook.find("ansible.builtin.service")
        assert pkg_pos < svc_pos

    def test_header_present(self):
        session  = self._make_session(["apt-get install -y nginx"])
        playbook = generate(session)
        assert "replay — auto-generated Ansible playbook" in playbook

    def test_summary_counts(self):
        session = self._make_session([
            "apt-get install -y nginx",    # mapped
            "systemctl start nginx",        # mapped
            "ls -la",                       # skipped
            "cat /etc/hosts",               # skipped
        ])
        s = summary(session)
        assert s["total_commands"]   == 4
        assert s["mapped_to_tasks"]  == 2
        assert s["skipped_readonly"] == 2

    def test_complex_session_produces_valid_playbook(self):
        """End-to-end: realistic server provisioning session."""
        import yaml
        cmds = [
            "sudo apt-get update",
            "sudo apt-get install -y nginx postgresql python3-pip git ufw",
            "sudo pip3 install gunicorn",
            "sudo useradd -m -s /bin/bash deploy",
            "sudo mkdir -p /opt/myapp/config",
            "sudo chown -R deploy:deploy /opt/myapp",
            "sudo git clone https://github.com/org/app.git /opt/myapp",
            "sudo ufw allow 22/tcp",
            "sudo ufw allow 80/tcp",
            "sudo ufw enable",
            "sudo systemctl enable --now nginx",
            "ls -la",
            "curl -I http://localhost",
            "exit",
        ]
        session  = self._make_session(cmds)
        playbook = generate(session)
        yml_part = "\n".join(l for l in playbook.splitlines() if not l.startswith("#"))
        parsed   = yaml.safe_load(yml_part)
        tasks    = parsed[0]["tasks"]
        modules  = [list(t.keys())[1] for t in tasks if len(t) > 1]

        assert "ansible.builtin.package" in modules
        assert "ansible.builtin.user"    in modules
        assert "ansible.builtin.git"     in modules
        assert "community.general.ufw"   in modules
        assert "ansible.builtin.service" in modules
        # read-only commands must not appear
        assert "ls" not in playbook
        assert "curl -I" not in playbook
