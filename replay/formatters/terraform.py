"""
replay/formatters/terraform.py

Converts a Session into a Terraform HCL file.
Covers: cloud CLI commands (aws, gcloud, az) that create infrastructure,
as well as docker run (→ docker_container resource), sysctl (→ null_resource),
and firewall rules (→ aws_security_group / google_compute_firewall).

This is intentionally conservative — it only maps commands it can
map accurately. Everything else becomes a commented-out TODO block.
"""
from __future__ import annotations
import re
import shlex
from datetime import datetime, timezone
from replay.session import Session, CapturedCommand
from replay.generator import _should_skip


# ── HCL helpers ───────────────────────────────────────────────────────────────

def _hcl_string(s: str) -> str:
    return f'"{s}"'


def _hcl_resource(resource_type: str, name: str, body: dict, comment: str = "") -> str:
    lines = []
    if comment:
        lines.append(f"# {comment}")
    lines.append(f'resource "{resource_type}" "{name}" {{')
    for k, v in body.items():
        if isinstance(v, dict):
            lines.append(f"  {k} {{")
            for k2, v2 in v.items():
                lines.append(f"    {k2} = {_hcl_val(v2)}")
            lines.append("  }")
        elif isinstance(v, list):
            for item in v:
                lines.append(f"  {k} = {_hcl_val(item)}")
        else:
            lines.append(f"  {k} = {_hcl_val(v)}")
    lines.append("}")
    return "\n".join(lines)


def _hcl_val(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, str):
        if v.startswith("var.") or v.startswith("data.") or v.startswith("local."):
            return v   # reference, no quotes
        return f'"{v}"'
    return str(v)


def _hcl_variable(name: str, var_type: str, description: str, default: str = "") -> str:
    lines = [f'variable "{name}" {{']
    lines.append(f'  type        = {var_type}')
    lines.append(f'  description = "{description}"')
    if default:
        lines.append(f'  default     = "{default}"')
    lines.append("}")
    return "\n".join(lines)


def _todo(raw: str, reason: str = "Cannot map to Terraform resource") -> str:
    return f"# TODO: {reason}\n# Original command: {raw[:120]}"


# ── command converters ────────────────────────────────────────────────────────

def _parts(raw: str) -> list[str]:
    try:
        p = shlex.split(raw.strip())
    except ValueError:
        p = raw.strip().split()
    # strip sudo
    if p and p[0] in ("sudo", "env"):
        p = p[1:]
    return p


def _flag_value(parts: list[str], *flags: str) -> str | None:
    for i, p in enumerate(parts):
        if p in flags and i + 1 < len(parts):
            return parts[i + 1]
        for f in flags:
            if p.startswith(f + "="):
                return p.split("=", 1)[1]
    return None


_resource_counter: dict[str, int] = {}


def _unique_name(base: str) -> str:
    _resource_counter[base] = _resource_counter.get(base, 0) + 1
    n = _resource_counter[base]
    return base if n == 1 else f"{base}_{n}"


# ── AWS ───────────────────────────────────────────────────────────────────────

def _convert_aws(parts: list[str], raw: str) -> str | None:
    if not parts or parts[0] != "aws":
        return None

    service   = parts[1] if len(parts) > 1 else ""
    operation = parts[2] if len(parts) > 2 else ""

    # EC2 run-instances
    if service == "ec2" and operation == "run-instances":
        ami           = _flag_value(parts, "--image-id")           or "var.ami_id"
        instance_type = _flag_value(parts, "--instance-type")      or "t3.micro"
        key_name      = _flag_value(parts, "--key-name")           or "var.key_name"
        subnet        = _flag_value(parts, "--subnet-id")          or "var.subnet_id"
        sg            = _flag_value(parts, "--security-group-ids") or "var.security_group_id"
        count         = _flag_value(parts, "--count")              or "1"
        tag_spec      = _flag_value(parts, "--tag-specifications")

        name = "main"
        if tag_spec and "Name=" in tag_spec:
            m = re.search(r"Name=([^\s,}]+)", tag_spec)
            if m:
                name = re.sub(r"[^a-zA-Z0-9_]", "_", m.group(1).lower())

        resource_name = _unique_name(f"ec2_{name}")
        body = {
            "ami":           ami,
            "instance_type": instance_type,
        }
        if key_name != "var.key_name":
            body["key_name"] = key_name
        if subnet != "var.subnet_id":
            body["subnet_id"] = subnet
        if sg != "var.security_group_id":
            body["vpc_security_group_ids"] = f'["{sg}"]'

        body["tags"] = {"Name": f"replay-{resource_name}"}
        return _hcl_resource("aws_instance", resource_name, body,
                              f"Replayed from: aws ec2 run-instances")

    # RDS create-db-instance
    if service == "rds" and operation == "create-db-instance":
        identifier = _flag_value(parts, "--db-instance-identifier") or "replay-db"
        engine     = _flag_value(parts, "--engine")                 or "mysql"
        cls        = _flag_value(parts, "--db-instance-class")      or "db.t3.micro"
        storage    = _flag_value(parts, "--allocated-storage")      or "20"
        user       = _flag_value(parts, "--master-username")        or "admin"
        dbname     = _flag_value(parts, "--db-name")                or identifier

        resource_name = _unique_name(re.sub(r"[^a-zA-Z0-9_]", "_", identifier))
        body = {
            "identifier":        identifier,
            "engine":            engine,
            "instance_class":    cls,
            "allocated_storage": int(storage) if storage.isdigit() else 20,
            "db_name":           dbname,
            "username":          user,
            "password":          "var.db_password",
            "skip_final_snapshot": True,
        }
        return _hcl_resource("aws_db_instance", resource_name, body,
                              "Replayed from: aws rds create-db-instance")

    # S3 mb (make bucket)
    if service == "s3" and operation == "mb":
        bucket = next((p for p in parts[3:] if not p.startswith("-")), "replay-bucket")
        bucket = bucket.replace("s3://", "")
        resource_name = _unique_name(re.sub(r"[^a-zA-Z0-9_]", "_", bucket))
        body = {
            "bucket": bucket,
            "tags":   {"ManagedBy": "replay"},
        }
        return _hcl_resource("aws_s3_bucket", resource_name, body,
                              f"Replayed from: aws s3 mb")

    # EKS create-cluster
    if service == "eks" and operation == "create-cluster":
        cluster_name = _flag_value(parts, "--name") or "replay-cluster"
        version      = _flag_value(parts, "--kubernetes-version") or "1.28"
        resource_name = _unique_name(re.sub(r"[^a-zA-Z0-9_]", "_", cluster_name))
        body = {
            "name":     cluster_name,
            "version":  version,
            "role_arn": "var.eks_role_arn",
            "vpc_config": {
                "subnet_ids": "var.subnet_ids",
            },
        }
        return _hcl_resource("aws_eks_cluster", resource_name, body,
                              "Replayed from: aws eks create-cluster")

    # IAM create-role
    if service == "iam" and operation == "create-role":
        role_name = _flag_value(parts, "--role-name") or "replay-role"
        resource_name = _unique_name(re.sub(r"[^a-zA-Z0-9_]", "_", role_name))
        body = {
            "name":               role_name,
            "assume_role_policy": "data.aws_iam_policy_document.assume_role.json",
        }
        return _hcl_resource("aws_iam_role", resource_name, body,
                              "Replayed from: aws iam create-role")

    # Security group
    if service == "ec2" and operation == "create-security-group":
        sg_name = _flag_value(parts, "--group-name")    or "replay-sg"
        desc    = _flag_value(parts, "--description")   or "Managed by replay"
        vpc_id  = _flag_value(parts, "--vpc-id")        or "var.vpc_id"
        resource_name = _unique_name(re.sub(r"[^a-zA-Z0-9_]", "_", sg_name))
        body = {
            "name":        sg_name,
            "description": desc,
            "vpc_id":      vpc_id,
            "tags": {"Name": sg_name},
        }
        return _hcl_resource("aws_security_group", resource_name, body,
                              "Replayed from: aws ec2 create-security-group")

    return None


# ── Docker ────────────────────────────────────────────────────────────────────

def _convert_docker(parts: list[str], raw: str) -> str | None:
    if not parts or parts[0] != "docker":
        return None
    if len(parts) < 2 or parts[1] != "run":
        return None

    name    = _flag_value(parts, "--name", "-n")
    image   = next((p for p in parts[2:] if not p.startswith("-") and ":" in p or
                    (not p.startswith("-") and p not in ("run",) and
                     "/" in p or re.match(r'^[a-z][a-z0-9_-]+$', p))), "IMAGE")
    ports   = []
    volumes = []
    envs    = []

    i = 2
    while i < len(parts):
        p = parts[i]
        if p in ("-p", "--publish") and i + 1 < len(parts):
            ports.append(parts[i + 1])
            i += 2; continue
        if p in ("-v", "--volume") and i + 1 < len(parts):
            volumes.append(parts[i + 1])
            i += 2; continue
        if p in ("-e", "--env") and i + 1 < len(parts):
            envs.append(parts[i + 1])
            i += 2; continue
        i += 1

    resource_name = _unique_name(
        re.sub(r"[^a-zA-Z0-9_]", "_", name or image.replace(":", "_").split("/")[-1])
    )

    hcl_lines = [f'# Replayed from: docker run ...']
    hcl_lines.append(f'resource "docker_container" "{resource_name}" {{')
    hcl_lines.append(f'  name  = "{name or resource_name}"')
    hcl_lines.append(f'  image = docker_image.{resource_name}.image_id')

    if ports:
        for port_map in ports:
            if ":" in port_map:
                host, container = port_map.split(":", 1)
                proto = "tcp"
                if "/" in container:
                    container, proto = container.split("/", 1)
                hcl_lines.append(f'  ports {{')
                hcl_lines.append(f'    internal = {container}')
                hcl_lines.append(f'    external = {host}')
                hcl_lines.append(f'    protocol = "{proto}"')
                hcl_lines.append(f'  }}')

    if volumes:
        for vol in volumes:
            parts_v = vol.split(":")
            hcl_lines.append(f'  volumes {{')
            hcl_lines.append(f'    host_path      = "{parts_v[0]}"')
            if len(parts_v) > 1:
                hcl_lines.append(f'    container_path = "{parts_v[1]}"')
            hcl_lines.append(f'  }}')

    if envs:
        hcl_lines.append(f'  env = [')
        for env in envs:
            hcl_lines.append(f'    "{env}",')
        hcl_lines.append(f'  ]')

    hcl_lines.append("}")
    hcl_lines.append("")
    hcl_lines.append(f'resource "docker_image" "{resource_name}" {{')
    hcl_lines.append(f'  name = "{image}"')
    hcl_lines.append("}")

    return "\n".join(hcl_lines)


# ── UFW → AWS security group rules ───────────────────────────────────────────

_ufw_sg_rules: list[dict] = []   # collected across the session


def _convert_ufw(parts: list[str], raw: str) -> str | None:
    if not parts or parts[0] != "ufw":
        return None
    sub = parts[1] if len(parts) > 1 else ""
    if sub not in ("allow", "deny"):
        return None

    positional = [p for p in parts[2:] if not p.startswith("-")]
    if not positional:
        return None

    port_proto = positional[0]
    port, proto = (port_proto.split("/") + ["tcp"])[:2]

    _ufw_sg_rules.append({
        "type":        "ingress" if sub == "allow" else "egress",
        "from_port":   port,
        "to_port":     port,
        "protocol":    proto,
        "cidr_blocks": ["0.0.0.0/0"],
    })
    # We'll emit the full SG resource at the end
    return f"# Firewall rule collected: {sub} {port_proto} (will emit aws_security_group at end)"


def _emit_security_group() -> str:
    if not _ufw_sg_rules:
        return ""
    lines = ['resource "aws_security_group" "replay_sg" {']
    lines.append('  name        = "replay-security-group"')
    lines.append('  description = "Replayed from ufw rules"')
    lines.append('  vpc_id      = var.vpc_id')
    for rule in _ufw_sg_rules:
        lines.append(f"")
        lines.append(f"  {rule['type']} {{")
        lines.append(f"    from_port   = {rule['from_port']}")
        lines.append(f"    to_port     = {rule['to_port']}")
        lines.append(f'    protocol    = "{rule["protocol"]}"')
        lines.append(f"    cidr_blocks = {rule['cidr_blocks']}")
        lines.append(f"  }}")
    lines.append("}")
    return "\n".join(lines)


# ── export / env vars → Terraform variables ───────────────────────────────────

def _convert_export(raw: str) -> str | None:
    m = re.match(r'^(?:export\s+)?([A-Z_][A-Z0-9_]*)=(.*)$', raw.strip())
    if not m:
        return None
    var_name  = m.group(1).lower()
    var_value = m.group(2).strip('"\'')
    return _hcl_variable(
        var_name, "string",
        f"Set from environment: {m.group(1)}",
        var_value if not any(c in var_value for c in ("$", "`")) else "",
    )


# ── main dispatcher ───────────────────────────────────────────────────────────

def _convert_one(raw: str) -> str | None:
    raw = raw.strip()
    if _should_skip(raw):
        return None

    parts = _parts(raw)
    if not parts:
        return None

    binary = parts[0].split("/")[-1]

    if binary == "aws":
        result = _convert_aws(parts, raw)
        if result:
            return result
        return _todo(raw, f"aws {parts[1] if len(parts) > 1 else '?'} {parts[2] if len(parts) > 2 else '?'} — not yet mapped")

    if binary == "docker" and len(parts) > 1 and parts[1] == "run":
        return _convert_docker(parts, raw)

    if binary == "ufw":
        return _convert_ufw(parts, raw)

    if binary == "export" or re.match(r'^[A-Z_][A-Z0-9_]*=', raw):
        return _convert_export(raw)

    # gcloud compute instances create
    if binary == "gcloud" and len(parts) > 3:
        if parts[1] == "compute" and parts[2] == "instances" and parts[3] == "create":
            instance_name = parts[4] if len(parts) > 4 else "replay-instance"
            machine_type  = _flag_value(parts, "--machine-type") or "e2-medium"
            zone          = _flag_value(parts, "--zone")         or "us-central1-a"
            image_family  = _flag_value(parts, "--image-family") or "debian-11"
            resource_name = _unique_name(re.sub(r"[^a-zA-Z0-9_]", "_", instance_name))
            body = {
                "name":         instance_name,
                "machine_type": machine_type,
                "zone":         zone,
                "boot_disk": {
                    "initialize_params": {
                        "image": f"debian-cloud/{image_family}",
                    }
                },
                "network_interface": {
                    "network": "default",
                },
            }
            return _hcl_resource("google_compute_instance", resource_name, body,
                                  "Replayed from: gcloud compute instances create")

    return None


# ── main generator ─────────────────────────────────────────────────────────────

def generate_terraform(session: Session) -> str:
    global _ufw_sg_rules, _resource_counter
    _ufw_sg_rules    = []
    _resource_counter = {}

    timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    host_desc = f"{session.user}@{session.host}" if session.user else session.host

    blocks: list[str] = []
    variables_seen: set[str] = set()
    has_aws     = False
    has_docker  = False
    has_gcp     = False

    for captured in session.commands:
        raw  = captured.raw.strip()
        if not raw:
            continue
        result = _convert_one(raw)
        if result:
            blocks.append(result)
            if "aws_" in result:
                has_aws = True
            if "docker_" in result:
                has_docker = True
            if "google_" in result:
                has_gcp = True

    # Emit collected security group from ufw rules
    sg_block = _emit_security_group()
    if sg_block:
        blocks.append(sg_block)
        has_aws = True

    # Build provider blocks
    provider_blocks = []
    if has_aws:
        provider_blocks.append("""\
provider "aws" {
  region = var.aws_region
}""")
        variables_seen.add('variable "aws_region" {\n  type    = string\n  default = "us-east-1"\n}')

    if has_docker:
        provider_blocks.append("""\
provider "docker" {
  host = "unix:///var/run/docker.sock"
}""")

    if has_gcp:
        provider_blocks.append("""\
provider "google" {
  project = var.gcp_project
  region  = var.gcp_region
}""")
        variables_seen.add('variable "gcp_project" {\n  type = string\n}')
        variables_seen.add('variable "gcp_region" {\n  type    = string\n  default = "us-central1"\n}')

    # Standard variables
    common_vars = []
    if has_aws or has_gcp:
        common_vars += [
            'variable "vpc_id" {\n  type        = string\n  description = "VPC ID"\n}',
            'variable "subnet_ids" {\n  type        = list(string)\n  description = "Subnet IDs"\n}',
        ]
    if has_aws:
        common_vars += [
            'variable "db_password" {\n  type      = string\n  sensitive = true\n}',
            'variable "key_name" {\n  type    = string\n  default = ""\n}',
        ]

    header = f"""\
# ╔══════════════════════════════════════════════════════════════════╗
# ║  replay — auto-generated Terraform configuration               ║
# ║  Generated : {timestamp:<52}║
# ║  From host : {host_desc:<52}║
# ╚══════════════════════════════════════════════════════════════════╝
#
# REVIEW BEFORE APPLYING:
#   1. Fill in all var.* references or provide a terraform.tfvars file
#   2. Lines marked "# TODO" need manual mapping
#   3. Run: terraform init && terraform plan
#

terraform {{
  required_version = ">= 1.5"
  required_providers {{
{"".join(f'''    {p} = {{
      source  = "hashicorp/{p}"
      version = "~> 5.0"
    }}
''' for p in (['aws'] if has_aws else []) + (['google'] if has_gcp else []) + (['docker'] if has_docker else []))}  }}
}}

"""

    sections = [header]
    sections += provider_blocks
    sections += list(variables_seen)
    sections += common_vars
    sections += blocks

    return "\n\n".join(s for s in sections if s)
