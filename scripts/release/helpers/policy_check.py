#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 Google LLC
#
# SPDX-License-Identifier: Apache-2.0

"""Static security policy and regression guards for GDC Gardener repositories.

Runs in Stage 1b of the release pipeline (across all GDC component checkouts and
gardener-gdc-ci itself) and in gardener-gdc-ci presubmit CI to prevent known
security vulnerabilities and CI trust-boundary weaknesses from regressing.

Uses Python 3 standard library only so it runs without external packages.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Iterable


SHA256_RE = re.compile(r"@sha256:[0-9a-f]{64}$")
IMAGE_DIGEST_PIN_RE = re.compile(r"(?:^|@)sha256:[0-9a-f]{64}$")
FROM_RE = re.compile(
    r"^\s*FROM\s+(?:--platform=\S+\s+)?(?P<image>\S+)(?:\s+[Aa][Ss]\s+(?P<alias>\S+))?",
    re.IGNORECASE,
)
USER_RE = re.compile(r"^\s*USER\s+(?P<user>\S+)", re.IGNORECASE)
TLS_BYPASS_SHELL_RE = re.compile(
    r"(?:--no-check-certificate|--insecure|\bcurl\b[^|;&\n]*\s-[A-Za-z]*k\b)"
)
GO_INSECURE_TLS_RE = re.compile(r"\bInsecureSkipVerify\s*:\s*true\b")
GO_INSTALL_LATEST_RE = re.compile(r"\bgo\s+install\b[^\n#]*@latest\b")
JWT_MULTI_HOUR_RE = re.compile(r"\b([2-9]|[1-9][0-9]+)\s*\*\s*time\.Hour\b")
CANARY_VALUE = 'canary"\n  injectedKey: pwned\n'
CANARY_BREAKOUT_RE = re.compile(r"^\s*injectedKey\s*:", re.MULTILINE)
VALUES_LATEST_TAG_RE = re.compile(
    r"(?::latest(?:[\"' \t]|$)|\btag\s*:\s*[\"']?latest[\"']?(?:\s|$))",
    re.IGNORECASE,
)
PRIVATE_DEV_REGISTRY_RE = re.compile(
    r"(?<![0-9.])(?:"
    r"(?:10(?:\.\d{1,3}){3}|172\.(?:1[6-9]|2\d|3[01])(?:\.\d{1,3}){2}|192\.168(?:\.\d{1,3}){2}):\d{1,5}(?:/|[\"' \t]|$)"
    r"|10\.200\.\d{1,3}\.\d{1,3}(?::\d{1,5}|/[A-Za-z])"
    r")"
)
WEBHOOK_CONFIG_RESOURCES = frozenset({"mutatingwebhookconfigurations", "validatingwebhookconfigurations"})
MUTATING_RBAC_VERBS = frozenset({"patch", "update", "delete", "*"})


@dataclasses.dataclass(frozen=True)
class Finding:
    rule_id: str
    severity: str  # "BLOCKING" or "ADVISORY"
    repo: str
    path: str
    message: str


def _iter_files(root: Path, globs: Iterable[str]) -> list[Path]:
    seen: set[Path] = set()
    results: list[Path] = []
    for pattern in globs:
        for path in sorted(root.glob(pattern)):
            if path.is_file() and path not in seen:
                seen.add(path)
                results.append(path)
    return results


def _rel(root: Path, path: Path) -> str:
    try:
        return str(path.relative_to(root))
    except ValueError:
        return str(path)


def _strip_shell_comment(line: str) -> str:
    stripped = line.lstrip()
    if stripped.startswith("#"):
        return ""
    return line


def _strip_yaml_comment_line(line: str) -> str:
    """Strip full-line or inline YAML comments outside quoted strings."""
    in_single = False
    in_double = False
    i = 0
    n = len(line)
    while i < n:
        ch = line[i]
        if ch == "\\" and in_double and i + 1 < n:
            i += 2
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            if i == 0 or line[i - 1].isspace():
                return line[:i]
        i += 1
    return line


def _strip_go_comments(text: str) -> str:
    """Remove Go // and /* */ comments while preserving string/rune literals and newlines."""
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        nxt = text[i + 1] if i + 1 < n else ""
        if ch == '"':
            out.append(ch)
            i += 1
            while i < n:
                c = text[i]
                out.append(c)
                if c == "\\" and i + 1 < n:
                    i += 1
                    out.append(text[i])
                elif c == '"':
                    i += 1
                    break
                i += 1
            continue
        if ch == "`":
            out.append(ch)
            i += 1
            while i < n:
                c = text[i]
                out.append(c)
                i += 1
                if c == "`":
                    break
            continue
        if ch == "'":
            out.append(ch)
            i += 1
            while i < n:
                c = text[i]
                out.append(c)
                if c == "\\" and i + 1 < n:
                    i += 1
                    out.append(text[i])
                elif c == "'":
                    i += 1
                    break
                i += 1
            continue
        if ch == "/" and nxt == "/":
            i += 2
            while i < n and text[i] != "\n":
                i += 1
            continue
        if ch == "/" and nxt == "*":
            i += 2
            while i < n:
                if text[i] == "*" and i + 1 < n and text[i + 1] == "/":
                    i += 2
                    break
                out.append("\n" if text[i] == "\n" else " ")
                i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _extract_brace_block(clean_go_text: str, open_brace_idx: int) -> str | None:
    """Return the substring inside balanced {...} starting at open_brace_idx in comment-free Go code."""
    n = len(clean_go_text)
    if open_brace_idx < 0 or open_brace_idx >= n or clean_go_text[open_brace_idx] != "{":
        return None
    depth = 1
    i = open_brace_idx + 1
    while i < n:
        ch = clean_go_text[i]
        if ch == '"':
            i += 1
            while i < n:
                if clean_go_text[i] == "\\" and i + 1 < n:
                    i += 2
                    continue
                if clean_go_text[i] == '"':
                    i += 1
                    break
                i += 1
            continue
        if ch == "`":
            i += 1
            while i < n and clean_go_text[i] != "`":
                i += 1
            i += 1
            continue
        if ch == "'":
            i += 1
            while i < n:
                if clean_go_text[i] == "\\" and i + 1 < n:
                    i += 2
                    continue
                if clean_go_text[i] == "'":
                    i += 1
                    break
                i += 1
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return clean_go_text[open_brace_idx + 1 : i]
        i += 1
    return None


def _extract_go_func_body(clean_go_text: str, func_pattern: str) -> str | None:
    """Extract the brace-balanced body of the first Go function matching func_pattern (ending in '{')."""
    m = re.search(func_pattern, clean_go_text, re.DOTALL)
    if not m:
        return None
    return _extract_brace_block(clean_go_text, m.end() - 1)


def _unquote_yaml_scalar(value: str) -> str:
    val = value.strip()
    if len(val) >= 2 and val[0] == val[-1] and val[0] in {"'", '"'}:
        return val[1:-1]
    return val


def _parse_yaml_inline_list(value: str) -> list[str]:
    val = value.strip()
    if not (val.startswith("[") and val.endswith("]")):
        return []
    inner = val[1:-1].strip()
    if not inner:
        return []
    return [_unquote_yaml_scalar(item) for item in inner.split(",") if item.strip()]


def _parse_rbac_rules(text: str) -> list[dict[str, list[str]]]:
    """Parse Kubernetes RBAC policy rule entries from a YAML/Helm template without external libraries."""
    rules: list[dict[str, list[str]]] = []
    in_rules = False
    rules_indent = -1
    current_rule: dict[str, list[str]] | None = None
    current_field: str | None = None

    def _flush() -> None:
        nonlocal current_rule, current_field
        if current_rule is not None:
            rules.append(current_rule)
            current_rule = None
            current_field = None

    rule_start_re = re.compile(r"^(\s*)-\s+(apiGroups|resources|resourceNames|verbs|nonResourceURLs)\s*:(.*)$")
    field_re = re.compile(r"^(\s*)(apiGroups|resources|resourceNames|verbs|nonResourceURLs)\s*:(.*)$")
    list_item_re = re.compile(r"^\s*-\s+(.+)$")

    for raw_line in text.splitlines():
        line = _strip_yaml_comment_line(raw_line).rstrip()
        stripped = line.strip()
        if not stripped:
            continue
        if stripped == "---":
            _flush()
            in_rules = False
            continue
        if stripped.startswith("{{") and not stripped.startswith("-"):
            continue

        indent = len(line) - len(line.lstrip(" "))
        if re.match(r"^\s*rules\s*:\s*$", line):
            _flush()
            in_rules = True
            rules_indent = indent
            continue

        if not in_rules:
            continue

        if indent <= rules_indent and not stripped.startswith("-"):
            _flush()
            in_rules = False
            continue

        m_start = rule_start_re.match(line)
        if m_start:
            _flush()
            current_rule = {
                "apiGroups": [],
                "resources": [],
                "resourceNames": [],
                "verbs": [],
                "nonResourceURLs": [],
            }
            field_name, rest = m_start.group(2), m_start.group(3).strip()
            if rest.startswith("["):
                current_rule[field_name].extend(_parse_yaml_inline_list(rest))
                current_field = None
            else:
                current_field = field_name
            continue

        m_field = field_re.match(line)
        if m_field and current_rule is not None:
            field_name, rest = m_field.group(2), m_field.group(3).strip()
            if rest.startswith("["):
                current_rule[field_name].extend(_parse_yaml_inline_list(rest))
                current_field = None
            else:
                current_field = field_name
            continue

        m_item = list_item_re.match(line)
        if m_item and current_rule is not None and current_field is not None:
            current_rule[current_field].append(_unquote_yaml_scalar(m_item.group(1)))

    _flush()
    return rules


def _parse_imagevector_entries(text: str) -> list[dict[str, str]]:
    """Parse top-level image entries (name, repository, tag) from Gardener imagevector/images.yaml."""
    entries: list[dict[str, str]] = []
    in_images = False
    entry_indent: int | None = None
    current: dict[str, str] | None = None

    name_re = re.compile(r"^(\s*)-\s+name\s*:\s*(.+)$")
    kv_re = re.compile(r"^(\s*)(repository|tag)\s*:\s*(.*)$")

    for raw_line in text.splitlines():
        line = _strip_yaml_comment_line(raw_line).rstrip()
        stripped = line.strip()
        if not stripped:
            continue
        indent = len(line) - len(line.lstrip(" "))
        if re.match(r"^\s*images\s*:\s*$", line):
            in_images = True
            continue
        if not in_images:
            continue
        if indent == 0 and not stripped.startswith("-"):
            break

        m_name = name_re.match(line)
        if m_name:
            ind = len(m_name.group(1))
            if entry_indent is None:
                entry_indent = ind
            if ind == entry_indent:
                if current is not None:
                    entries.append(current)
                current = {"name": _unquote_yaml_scalar(m_name.group(2))}
                continue

        if current is not None and entry_indent is not None:
            m_kv = kv_re.match(line)
            if m_kv and len(m_kv.group(1)) == entry_indent + 2:
                current[m_kv.group(2)] = _unquote_yaml_scalar(m_kv.group(3))

    if current is not None:
        entries.append(current)
    return entries


def check_dockerfile_pinning(repo_name: str, repo_dir: Path) -> list[Finding]:
    """DOCKER-PIN-001: Pin external Dockerfile FROM images by SHA256 digest and run non-root."""
    dockerfile = repo_dir / "Dockerfile"
    if not dockerfile.is_file():
        return []

    findings: list[Finding] = []
    aliases: set[str] = set()
    stage_users: dict[str, str] = {}
    current_stage_idx = 0
    current_alias = ""
    current_base = ""
    final_user = ""
    final_base = ""

    for lineno, raw_line in enumerate(dockerfile.read_text(encoding="utf-8").splitlines(), 1):
        line = _strip_shell_comment(raw_line)
        if not line:
            continue
        m_from = FROM_RE.match(line)
        if m_from:
            current_stage_idx += 1
            image = m_from.group("image")
            alias = (m_from.group("alias") or "").lower()
            img_lower = image.lower()
            if img_lower != "scratch" and img_lower not in aliases:
                if not SHA256_RE.search(image):
                    findings.append(
                        Finding(
                            "DOCKER-PIN-001",
                            "BLOCKING",
                            repo_name,
                            f"Dockerfile:{lineno}",
                            f"External base image '{image}' is not pinned by @sha256 digest.",
                        )
                    )
            current_alias = alias or f"stage-{current_stage_idx}"
            current_base = img_lower
            inherited = stage_users.get(img_lower, "")
            stage_users[current_alias] = inherited
            final_user = inherited
            final_base = img_lower
            if alias:
                aliases.add(alias)
            continue

        m_user = USER_RE.match(line)
        if m_user and current_stage_idx > 0:
            user_val = m_user.group("user")
            stage_users[current_alias] = user_val
            final_user = user_val

    if current_stage_idx > 0 and final_base != "scratch":
        user_head = final_user.split(":", 1)[0].strip().lower()
        if not user_head or user_head in {"root", "0"}:
            findings.append(
                Finding(
                    "DOCKER-PIN-001",
                    "BLOCKING",
                    repo_name,
                    "Dockerfile",
                    f"Final stage does not set a non-root USER (resolved USER='{final_user or '<unset>'}').",
                )
            )
    return findings


def check_tls_bypass(repo_name: str, repo_dir: Path) -> list[Finding]:
    """TLS-BYPASS-001: Disallow TLS verification bypass in scripts, workflows, and non-test Go code."""
    findings: list[Finding] = []

    shell_and_wf = _iter_files(
        repo_dir,
        ("scripts/**/*.sh", "scripts/*.sh", ".github/workflows/*.yaml", ".github/workflows/*.yml"),
    )
    for path in shell_and_wf:
        if path.name.endswith("_test.sh"):
            continue
        for lineno, raw_line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            line = _strip_shell_comment(raw_line)
            if not line:
                continue
            if TLS_BYPASS_SHELL_RE.search(line):
                findings.append(
                    Finding(
                        "TLS-BYPASS-001",
                        "BLOCKING",
                        repo_name,
                        f"{_rel(repo_dir, path)}:{lineno}",
                        "Disallowed TLS verification bypass flag (--no-check-certificate, --insecure, or curl -k).",
                    )
                )

    for path in _iter_files(repo_dir, ("**/*.go",)):
        rel = _rel(repo_dir, path)
        if path.name.endswith("_test.go") or rel.startswith(("vendor/", ".tools/")):
            continue
        for lineno, raw_line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            code = raw_line.split("//", 1)[0]
            if GO_INSECURE_TLS_RE.search(code):
                findings.append(
                    Finding(
                        "TLS-BYPASS-001",
                        "BLOCKING",
                        repo_name,
                        f"{rel}:{lineno}",
                        "Disallowed InsecureSkipVerify: true in non-test Go source.",
                    )
                )

    return findings


def check_go_tool_pinning(repo_name: str, repo_dir: Path) -> list[Finding]:
    """GO-TOOL-PIN-001: Disallow floating `go install ...@latest` in Makefiles, scripts, and workflows."""
    findings: list[Finding] = []
    targets = _iter_files(
        repo_dir,
        ("Makefile", "scripts/**/*.sh", "scripts/*.sh", ".github/workflows/*.yaml", ".github/workflows/*.yml"),
    )
    for path in targets:
        if path.name.endswith("_test.sh"):
            continue
        for lineno, raw_line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            line = _strip_shell_comment(raw_line)
            if not line:
                continue
            if GO_INSTALL_LATEST_RE.search(line):
                findings.append(
                    Finding(
                        "GO-TOOL-PIN-001",
                        "BLOCKING",
                        repo_name,
                        f"{_rel(repo_dir, path)}:{lineno}",
                        "Unpinned `go install ...@latest`; pin tool installations to an explicit version.",
                    )
                )
    return findings


def check_jwt_claims(repo_name: str, repo_dir: Path) -> list[Finding]:
    """JWT-TTL-001: Ensure STS assertion JWTs are short-lived (<=1h) and set jti (ID) and NotBefore."""
    findings: list[Finding] = []
    for path in _iter_files(repo_dir, ("**/pkg/auth/jwt.go",)):
        rel = _rel(repo_dir, path)
        if rel.startswith("vendor/"):
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        if "RegisteredClaims" not in text:
            continue
        m = JWT_MULTI_HOUR_RE.search(text)
        if m:
            findings.append(
                Finding(
                    "JWT-TTL-001",
                    "BLOCKING",
                    repo_name,
                    rel,
                    f"STS assertion JWT expiration exceeds 1 hour ('{m.group(0)}').",
                )
            )
        if not re.search(r"\bID\s*:", text):
            findings.append(
                Finding(
                    "JWT-TTL-001",
                    "BLOCKING",
                    repo_name,
                    rel,
                    "STS assertion JWT claims missing 'ID' (jti) replay-mitigation claim.",
                )
            )
        if not re.search(r"\bNotBefore\s*:", text):
            findings.append(
                Finding(
                    "JWT-TTL-001",
                    "BLOCKING",
                    repo_name,
                    rel,
                    "STS assertion JWT claims missing 'NotBefore' (nbf) claim.",
                )
            )
    return findings


def check_helm_quoting(repo_dir: Path, *, run_helm_canary: bool = True) -> list[Finding]:
    """HELM-QUOTE-001: Verify security-sensitive Helm templates quote scalar values and resist injection."""
    repo_name = "gardener-extension-provider-gdc"
    findings: list[Finding] = []

    mc_tpl = repo_dir / "charts/internal/machineclass/templates/machineclass.yaml"
    if mc_tpl.is_file():
        text = mc_tpl.read_text(encoding="utf-8")
        for field in (
            "addressPoolName",
            "subnetName",
            "project",
            "orgClusterURL",
            "registryURL",
            "caData",
            "machineType",
        ):
            m = re.search(rf"^\s*{field}\s*:\s*(.+)$", text, re.MULTILINE)
            if not m or "| quote" not in m.group(1):
                findings.append(
                    Finding(
                        "HELM-QUOTE-001",
                        "BLOCKING",
                        repo_name,
                        "charts/internal/machineclass/templates/machineclass.yaml",
                        f"MachineClass field '{field}' must be piped through '| quote'.",
                    )
                )
        if re.search(r"toYaml\s+\$machineClass\.annotations\s*\|\s*indent\s+2\b", text):
            findings.append(
                Finding(
                    "HELM-QUOTE-001",
                    "BLOCKING",
                    repo_name,
                    "charts/internal/machineclass/templates/machineclass.yaml",
                    "MachineClass providerSpec.annotations must use 'indent 4' (not 'indent 2').",
                )
            )

    cpc_tpl = repo_dir / "charts/internal/cloud-provider-config/templates/cloud-provider-config.yaml"
    if cpc_tpl.is_file():
        text = cpc_tpl.read_text(encoding="utf-8")
        for key in ("project", "region", "global-management-server-url", "ca", "name", "management-api"):
            m = re.search(rf"^\s*{re.escape(key)}\s*=\s*(.+)$", text, re.MULTILINE)
            if not m or "| quote" not in m.group(1):
                findings.append(
                    Finding(
                        "HELM-QUOTE-001",
                        "BLOCKING",
                        repo_name,
                        "charts/internal/cloud-provider-config/templates/cloud-provider-config.yaml",
                        f"cloudprovider.conf field '{key}' must be piped through '| quote'.",
                    )
                )

    kvcsi_tpl = (
        repo_dir
        / "charts/internal/seed-controlplane/charts/csi-driver-controller/templates/kvcsi-driver-config.yaml"
    )
    if kvcsi_tpl.is_file():
        text = kvcsi_tpl.read_text(encoding="utf-8")
        for key in ("infraClusterLabels", "infraClusterNamespace"):
            m = re.search(rf"^\s*{key}\s*:\s*(.+)$", text, re.MULTILINE)
            if not m or "| quote" not in m.group(1):
                findings.append(
                    Finding(
                        "HELM-QUOTE-001",
                        "BLOCKING",
                        repo_name,
                        "charts/internal/seed-controlplane/charts/csi-driver-controller/templates/kvcsi-driver-config.yaml",
                        f"kvcsi-driver-config field '{key}' must be piped through '| quote'.",
                    )
                )

    if run_helm_canary and shutil.which("helm"):
        findings.extend(_run_helm_canary_checks(repo_dir))

    return findings


def _run_helm_canary_checks(repo_dir: Path) -> list[Finding]:
    repo_name = "gardener-extension-provider-gdc"
    findings: list[Finding] = []
    canary_cases = [
        (
            "charts/internal/cloud-provider-config",
            None,
            {
                "project": CANARY_VALUE,
                "region": "us-west6-a",
                "globalManagementServerURL": "https://global.example.invalid",
                "caData": "Y2E=",
                "zones": [{"name": "zone-a", "managementAPI": "https://mgmt.example.invalid"}],
            },
        ),
        (
            "charts/internal/machineclass",
            None,
            {
                "machineClasses": [
                    {
                        "name": "mc-canary",
                        "project": CANARY_VALUE,
                        "addressPoolName": "pool",
                        "subnetName": "subnet",
                        "orgClusterURL": "https://org.example.invalid",
                        "registryURL": "reg.example.invalid",
                        "caData": "Y2E=",
                        "machineType": "n2-standard-2",
                        "disks": [{"name": "boot"}],
                        "secret": {"cloudConfig": "#cloud-config"},
                        "credentialsSecretRef": {"name": "cloudprovider", "namespace": "shoot--test"},
                    }
                ]
            },
        ),
        (
            "charts/internal/seed-controlplane/charts/csi-driver-controller",
            "templates/kvcsi-driver-config.yaml",
            {
                "global": {"genericTokenKubeconfigSecretName": "generic-token-kubeconfig"},
                "infraClusterLabels": "k=v",
                "infraClusterNamespace": CANARY_VALUE,
            },
        ),
    ]

    with tempfile.TemporaryDirectory(prefix="gdc-helm-canary-") as tmpdir:
        for idx, (chart_rel, show_only, values_obj) in enumerate(canary_cases):
            chart_dir = repo_dir / chart_rel
            if not (chart_dir / "Chart.yaml").is_file():
                continue
            values_file = Path(tmpdir) / f"values-{idx}.json"
            values_file.write_text(json.dumps(values_obj), encoding="utf-8")
            cmd = ["helm", "template", f"canary-{idx}", str(chart_dir), "-f", str(values_file)]
            if show_only:
                cmd.extend(["-s", show_only])
            res = subprocess.run(cmd, capture_output=True, text=True, check=False)
            if res.returncode != 0:
                findings.append(
                    Finding(
                        "HELM-QUOTE-001",
                        "BLOCKING",
                        repo_name,
                        chart_rel,
                        f"Helm canary render failed: {res.stderr.strip() or res.stdout.strip()}",
                    )
                )
                continue
            if CANARY_BREAKOUT_RE.search(res.stdout):
                findings.append(
                    Finding(
                        "HELM-QUOTE-001",
                        "BLOCKING",
                        repo_name,
                        chart_rel,
                        "Helm canary value broke out into an injected YAML/INI line (unquoted scalar interpolation).",
                    )
                )
    return findings


def check_terraform_permissions(repo_dir: Path) -> list[Finding]:
    """TF-PERM-001: Ensure Terraform local_file resources write credentials with mode 0600."""
    repo_name = "gardener-extension-provider-gdc"
    findings: list[Finding] = []
    tf_files = _iter_files(repo_dir, ("gdc-sa-auth-plugin/terraform/*.tf",))
    block_re = re.compile(r'resource\s+"local_file"\s+"([^"]+)"\s*\{(.*?)\n\}', re.DOTALL)
    perm_re = re.compile(r'^\s*file_permission\s*=\s*"0600"\s*$', re.MULTILINE)
    for path in tf_files:
        text = path.read_text(encoding="utf-8", errors="replace")
        for m in block_re.finditer(text):
            res_name, body = m.group(1), m.group(2)
            if not perm_re.search(body):
                findings.append(
                    Finding(
                        "TF-PERM-001",
                        "BLOCKING",
                        repo_name,
                        _rel(repo_dir, path),
                        f'Terraform local_file.{res_name} must set file_permission = "0600".',
                    )
                )
    return findings


def check_ocm_sast_skip(repo_dir: Path) -> list[Finding]:
    """OCM-SAST-001: Prevent re-introducing SAST skip labels in .ocm/base-component.yaml."""
    base_comp = repo_dir / ".ocm/base-component.yaml"
    if not base_comp.is_file():
        return []
    text = base_comp.read_text(encoding="utf-8", errors="replace")
    if re.search(r"(?:skip[-_]?sast|sast[-_]?scan\s*:\s*skip|sast\b[^\n]*skipped)", text, re.IGNORECASE):
        return [
            Finding(
                "OCM-SAST-001",
                "BLOCKING",
                "gardener-extension-provider-gdc",
                ".ocm/base-component.yaml",
                "Disallowed SAST skip label in OCM base component descriptor.",
            )
        ]
    return []


def check_ci_trust_boundary(repo_name: str, repo_dir: Path) -> list[Finding]:
    """CI-TRUST-001: Guard presubmit integration test workflow and scripts against trust-boundary regressions."""
    findings: list[Finding] = []

    wf = repo_dir / ".github/workflows/integration-test.yaml"
    if wf.is_file():
        text = wf.read_text(encoding="utf-8", errors="replace")
        if re.search(r"source\s+\./scripts/ci-common\.sh", text):
            findings.append(
                Finding(
                    "CI-TRUST-001",
                    "BLOCKING",
                    repo_name,
                    ".github/workflows/integration-test.yaml",
                    "Workflow must load scripts/ci-common.sh strictly from origin/main (no fallback to ./scripts/ci-common.sh).",
                )
            )
        if "pr_number:" in text and "head_sha:" not in text:
            findings.append(
                Finding(
                    "CI-TRUST-001",
                    "BLOCKING",
                    repo_name,
                    ".github/workflows/integration-test.yaml",
                    "workflow_dispatch accepts pr_number without a head_sha commit-pinning input.",
                )
            )

    ci_common = repo_dir / "scripts/ci-common.sh"
    if ci_common.is_file():
        text = ci_common.read_text(encoding="utf-8", errors="replace")
        # Check for old author_association-based authorization fallback
        if re.search(r'MEMBER\|OWNER\|COLLABORATOR|OWNER\|MEMBER\|COLLABORATOR', text):
            findings.append(
                Finding(
                    "CI-TRUST-001",
                    "BLOCKING",
                    repo_name,
                    "scripts/ci-common.sh",
                    "author_association (MEMBER/OWNER/COLLABORATOR) must not authorize staging runs; use OWNERS files on origin/main only.",
                )
            )
        if re.search(r"origin/main:scripts/ci-common\.sh.*\|\|.*cp\s+scripts/ci-common\.sh", text):
            findings.append(
                Finding(
                    "CI-TRUST-001",
                    "BLOCKING",
                    repo_name,
                    "scripts/ci-common.sh",
                    "prepare_trusted_ci_files must not fall back to checked-out scripts/ci-common.sh.",
                )
            )

    return findings


def check_mcm_core_hardening(repo_dir: Path) -> list[Finding]:
    """MCM-INIT-001: Prevent shell-injection regression in CA init script and empty-label ListMachines."""
    repo_name = "machine-controller-manager-provider-gdc"
    core_go = repo_dir / "pkg/provider/core.go"
    if not core_go.is_file():
        return []
    text = core_go.read_text(encoding="utf-8", errors="replace")
    findings: list[Finding] = []

    if "shellQuote(" not in text:
        findings.append(
            Finding(
                "MCM-INIT-001",
                "BLOCKING",
                repo_name,
                "pkg/provider/core.go",
                "CA init script renderer must use shell quoting (shellQuote) instead of Go %q formatting.",
            )
        )
    if not re.search(r"len\(\s*(?:providerSpec|spec)\.Labels\s*\)\s*==\s*0", text):
        findings.append(
            Finding(
                "MCM-INIT-001",
                "BLOCKING",
                repo_name,
                "pkg/provider/core.go",
                "ListMachines must reject empty providerSpec/spec.Labels to prevent project-wide VM listing.",
            )
        )
    return findings


def check_token_uri_validation(repo_name: str, repo_dir: Path) -> list[Finding]:
    """GDC-AUTH-URI-001: Ensure credential loaders enforce validateTokenURI."""
    candidates = [
        repo_dir / "pkg/gdc/serviceaccount.go",
        repo_dir / "pkg/spi/spi.go",
        repo_dir / "pkg/cloudprovider/gdc/config.go",
    ]
    existing = [p for p in candidates if p.is_file()]
    if not existing:
        return []
    for path in existing:
        text = path.read_text(encoding="utf-8", errors="replace")
        if re.search(r"\bfunc\s+[Vv]alidateTokenURI\s*\(", text):
            return []
    return [
        Finding(
            "GDC-AUTH-URI-001",
            "BLOCKING",
            repo_name,
            _rel(repo_dir, existing[0]),
            "Credential loader missing validateTokenURI check.",
        )
    ]


def _check_ext_rbac_least_privilege(repo_dir: Path) -> list[Finding]:
    """EXT-RBAC-001: Enforce least-privilege RBAC across provider, admission, and shoot CCM charts."""
    repo_name = "gardener-extension-provider-gdc"
    findings: list[Finding] = []

    for path in _iter_files(
        repo_dir,
        (
            "charts/extension-provider/templates/rbac*.yaml",
            "charts/extension-provider/templates/rbac*.yml",
        ),
    ):
        rel = _rel(repo_dir, path)
        rules = _parse_rbac_rules(path.read_text(encoding="utf-8", errors="replace"))
        if any("*" in r["verbs"] or "*" in r["resources"] for r in rules):
            findings.append(
                Finding(
                    "EXT-RBAC-001",
                    "ADVISORY",
                    repo_name,
                    rel,
                    "Provider RBAC template uses wildcard '*' in verbs or resources.",
                )
            )
        if any(
            (set(r["resources"]) & WEBHOOK_CONFIG_RESOURCES)
            and (set(r["verbs"]) & MUTATING_RBAC_VERBS)
            and not r["resourceNames"]
            for r in rules
        ):
            findings.append(
                Finding(
                    "EXT-RBAC-001",
                    "ADVISORY",
                    repo_name,
                    rel,
                    "Provider RBAC grants unscoped mutating access to webhook configurations without resourceNames.",
                )
            )

    for path in _iter_files(
        repo_dir,
        (
            "charts/internal/shoot-system-components/charts/cloud-controller-manager/templates/*.yaml",
            "charts/internal/shoot-system-components/charts/cloud-controller-manager/templates/*.yml",
        ),
    ):
        rel = _rel(repo_dir, path)
        non_comment = "\n".join(
            _strip_yaml_comment_line(line)
            for line in path.read_text(encoding="utf-8", errors="replace").splitlines()
        )
        if re.search(r"\bcluster-admin\b", non_comment):
            findings.append(
                Finding(
                    "EXT-RBAC-001",
                    "ADVISORY",
                    repo_name,
                    rel,
                    "Shoot cloud-controller-manager still binds to cluster-admin.",
                )
            )
        if "resources.gardener.cloud/keep-object" in non_comment:
            findings.append(
                Finding(
                    "EXT-RBAC-001",
                    "ADVISORY",
                    repo_name,
                    rel,
                    "Shoot cloud-controller-manager RBAC sets resources.gardener.cloud/keep-object, preventing upgrade reconciliation.",
                )
            )

    admission_rbac = repo_dir / "charts/extension-admission/charts/application/templates/rbac.yaml"
    if admission_rbac.is_file():
        rel = _rel(repo_dir, admission_rbac)
        rules = _parse_rbac_rules(admission_rbac.read_text(encoding="utf-8", errors="replace"))
        if any("*" in r["verbs"] or "*" in r["resources"] for r in rules):
            findings.append(
                Finding(
                    "EXT-RBAC-001",
                    "ADVISORY",
                    repo_name,
                    rel,
                    "Admission application RBAC uses wildcard '*' in verbs or resources.",
                )
            )
        if any(
            (set(r["resources"]) & WEBHOOK_CONFIG_RESOURCES)
            and (set(r["verbs"]) & MUTATING_RBAC_VERBS)
            and not r["resourceNames"]
            for r in rules
        ):
            findings.append(
                Finding(
                    "EXT-RBAC-001",
                    "ADVISORY",
                    repo_name,
                    rel,
                    "Admission application RBAC grants unscoped patch/update on webhook configurations without resourceNames.",
                )
            )

    return findings


def _check_ext_image_pinning(repo_dir: Path) -> list[Finding]:
    """EXT-IMAGE-001: Require digest pinning for CCM/MCM in imagevector and forbid :latest or private dev IP registries in chart values."""
    repo_name = "gardener-extension-provider-gdc"
    findings: list[Finding] = []

    images_yaml = repo_dir / "imagevector/images.yaml"
    if images_yaml.is_file():
        text = images_yaml.read_text(encoding="utf-8", errors="replace")
        entries = _parse_imagevector_entries(text)
        for entry in entries:
            name = entry.get("name", "")
            if name != "cloud-controller-manager" and not name.startswith("machine-controller-manager"):
                continue
            tag = entry.get("tag", "")
            repo = entry.get("repository", "")
            if not (IMAGE_DIGEST_PIN_RE.search(tag) or SHA256_RE.search(repo)):
                findings.append(
                    Finding(
                        "EXT-IMAGE-001",
                        "ADVISORY",
                        repo_name,
                        "imagevector/images.yaml",
                        f"Release-managed image '{name}' in imagevector/images.yaml is not pinned by a 64-hex @sha256 digest.",
                    )
                )

    for path in _iter_files(repo_dir, ("charts/**/values.yaml", "charts/values.yaml")):
        rel = _rel(repo_dir, path)
        for lineno, raw_line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            line = _strip_yaml_comment_line(raw_line)
            if not line.strip():
                continue
            if VALUES_LATEST_TAG_RE.search(line):
                findings.append(
                    Finding(
                        "EXT-IMAGE-001",
                        "ADVISORY",
                        repo_name,
                        f"{rel}:{lineno}",
                        "Chart values.yaml references mutable ':latest' image tag.",
                    )
                )
            if PRIVATE_DEV_REGISTRY_RE.search(line):
                findings.append(
                    Finding(
                        "EXT-IMAGE-001",
                        "ADVISORY",
                        repo_name,
                        f"{rel}:{lineno}",
                        "Chart values.yaml references a hardcoded private RFC1918 registry address.",
                    )
                )

    return findings


def _check_ext_backup_credentials(repo_dir: Path) -> list[Finding]:
    """EXT-BACKUP-001: Ensure shoot ETCD backup secrets strip organization API credentials and backup_secret.json omits them."""
    repo_name = "gardener-extension-provider-gdc"
    findings: list[Finding] = []

    entry_act = repo_dir / "pkg/controller/backupentry/actuator.go"
    if entry_act.is_file():
        clean = _strip_go_comments(entry_act.read_text(encoding="utf-8", errors="replace"))
        body = _extract_go_func_body(clean, r"\bfunc\s*\([^)]*\)\s*GetETCDSecretData\s*\([^)]*\)[^{]*\{")
        if body is not None:
            if re.search(r"\breturn\s+backupSecretData\s*,\s*nil\b", body):
                findings.append(
                    Finding(
                        "EXT-BACKUP-001",
                        "ADVISORY",
                        repo_name,
                        "pkg/controller/backupentry/actuator.go",
                        "GetETCDSecretData returns backupSecretData unchanged without stripping organization API credentials.",
                    )
                )
            elif not (
                re.search(r'(?:ServiceAccountJSONField|"serviceaccount\.json")', body)
                and re.search(r'(?:GDCHConfigJSONField|"gdch-config")', body)
            ):
                findings.append(
                    Finding(
                        "EXT-BACKUP-001",
                        "ADVISORY",
                        repo_name,
                        "pkg/controller/backupentry/actuator.go",
                        "GetETCDSecretData does not strip both serviceaccount.json and gdch-config from shoot backup secrets.",
                    )
                )

    bucket_act = repo_dir / "pkg/controller/backupbucket/actuator.go"
    if bucket_act.is_file():
        clean = _strip_go_comments(bucket_act.read_text(encoding="utf-8", errors="replace"))
        m = re.search(r"\bbackupSecretJSON\s*:?=\s*map\[string\](?:interface\{\}|any)\s*\{", clean)
        if m:
            block = _extract_brace_block(clean, m.end() - 1)
            if block is not None and re.search(
                r'(?:"serviceaccount\.json"|"gdch-config"|ServiceAccountJSONField|GDCHConfigJSONField)',
                block,
            ):
                findings.append(
                    Finding(
                        "EXT-BACKUP-001",
                        "ADVISORY",
                        repo_name,
                        "pkg/controller/backupbucket/actuator.go",
                        "backupSecretJSON embeds serviceaccount.json or gdch-config inside backup_secret.json.",
                    )
                )

    return findings


def _check_ext_storage_hardening(repo_dir: Path) -> list[Finding]:
    """EXT-STORAGE-001: Ensure parsed URL host validation and RBAC-anchored shared-namespace lookup precedence in storage.go."""
    repo_name = "gardener-extension-provider-gdc"
    storage_go = repo_dir / "pkg/gdc/storage/storage.go"
    if not storage_go.is_file():
        return []

    findings: list[Finding] = []
    clean = _strip_go_comments(storage_go.read_text(encoding="utf-8", errors="replace"))

    if re.search(r"\bstrings\.Contains\s*\([^)]*OrgClusterURL", clean):
        findings.append(
            Finding(
                "EXT-STORAGE-001",
                "ADVISORY",
                repo_name,
                "pkg/gdc/storage/storage.go",
                "OrgClusterURL validation uses strings.Contains instead of parsed HTTPS URL host validation.",
            )
        )
    else:
        validate_body = _extract_go_func_body(clean, r"\bfunc\s+validateOrgClusterURL\s*\([^)]*\)[^{]*\{")
        if validate_body is not None and "url.Parse(" not in validate_body:
            findings.append(
                Finding(
                    "EXT-STORAGE-001",
                    "ADVISORY",
                    repo_name,
                    "pkg/gdc/storage/storage.go",
                    "validateOrgClusterURL does not parse OrgClusterURL with url.Parse.",
                )
            )

    access_body = _extract_go_func_body(clean, r"\bfunc\s+GetAccessKeyAndKeyID\s*\([^)]*\)[^{]*\{")
    if access_body is not None:
        proj_idx = access_body.find("getAccessKeysFromProjectNamespace(")
        shared_idx = access_body.find("getAccessKeysFromSharedNamespace(")
        if proj_idx != -1 and shared_idx != -1 and proj_idx < shared_idx:
            findings.append(
                Finding(
                    "EXT-STORAGE-001",
                    "ADVISORY",
                    repo_name,
                    "pkg/gdc/storage/storage.go",
                    "GetAccessKeyAndKeyID queries getAccessKeysFromProjectNamespace before getAccessKeysFromSharedNamespace.",
                )
            )

    return findings


def _check_ext_etcd_bucket_matching(repo_dir: Path) -> list[Finding]:
    """EXT-ETCD-001: Enforce exact BackupBucket matching and nil-safe Store.Container dereference in etcd webhook."""
    repo_name = "gardener-extension-provider-gdc"
    etcd_go = repo_dir / "pkg/webhook/utils/etcd.go"
    if not etcd_go.is_file():
        return []

    findings: list[Finding] = []
    clean = _strip_go_comments(etcd_go.read_text(encoding="utf-8", errors="replace"))

    if re.search(r"\beitherContains\b", clean):
        findings.append(
            Finding(
                "EXT-ETCD-001",
                "ADVISORY",
                repo_name,
                "pkg/webhook/utils/etcd.go",
                "EnsureETCDBackup uses bidirectional substring helper eitherContains instead of exact bucket matching.",
            )
        )

    body = _extract_go_func_body(clean, r"\bfunc\s+EnsureETCDBackup\s*\([^)]*\)[^{]*\{")
    if body is not None:
        deref = re.search(r"\*etcd\.Spec\.Backup\.Store\.Container\b", body)
        if deref and not re.search(r"\betcd\.Spec\.Backup\.Store\.Container\s*(?:==|!=)\s*nil\b", body[: deref.start()]):
            findings.append(
                Finding(
                    "EXT-ETCD-001",
                    "ADVISORY",
                    repo_name,
                    "pkg/webhook/utils/etcd.go",
                    "EnsureETCDBackup dereferences *etcd.Spec.Backup.Store.Container without a preceding nil check.",
                )
            )

    return findings


def _check_ext_admission_validation(repo_dir: Path) -> list[Finding]:
    """EXT-ADMISSION-001: Guard Shoot CIDR overlap validation and NamespacedCloudProfile image/project validation."""
    repo_name = "gardener-extension-provider-gdc"
    findings: list[Finding] = []

    shoot_go = repo_dir / "pkg/admission/validator/shoot.go"
    if shoot_go.is_file():
        clean = _strip_go_comments(shoot_go.read_text(encoding="utf-8", errors="replace"))
        body = _extract_go_func_body(clean, r"\bfunc\s*\([^)]*\)\s*validateNodeCIDRNotOverlap\s*\([^)]*\)[^{]*\{")
        if body is not None:
            for m in re.finditer(r"\bif\s+([^{]+)\{", body):
                cond = m.group(1)
                if (
                    re.search(
                        r"\b(?:shootName|shoot\.Name)\s*==\s*otherShoot\.Name\b"
                        r"|\botherShoot\.Name\s*==\s*(?:shootName|shoot\.Name)\b",
                        cond,
                    )
                    and "Namespace" not in cond
                ):
                    findings.append(
                        Finding(
                            "EXT-ADMISSION-001",
                            "ADVISORY",
                            repo_name,
                            "pkg/admission/validator/shoot.go",
                            "validateNodeCIDRNotOverlap skips shoots by name without comparing namespaces.",
                        )
                    )
                    break
            if re.search(r",\s*_\s*:?=\s*DecodeInfrastructureConfig\s*\(", body):
                findings.append(
                    Finding(
                        "EXT-ADMISSION-001",
                        "ADVISORY",
                        repo_name,
                        "pkg/admission/validator/shoot.go",
                        "validateNodeCIDRNotOverlap discards DecodeInfrastructureConfig error instead of failing closed.",
                    )
                )
            if re.search(r",\s*_\s*:?=\s*net\.ParseCIDR\s*\(", body):
                findings.append(
                    Finding(
                        "EXT-ADMISSION-001",
                        "ADVISORY",
                        repo_name,
                        "pkg/admission/validator/shoot.go",
                        "validateNodeCIDRNotOverlap discards net.ParseCIDR error instead of failing closed.",
                    )
                )

    ncp_go = repo_dir / "pkg/admission/validator/namespacedcloudprofile.go"
    if ncp_go.is_file():
        clean = _strip_go_comments(ncp_go.read_text(encoding="utf-8", errors="replace"))
        if "ValidateMachineImageRef" not in clean:
            findings.append(
                Finding(
                    "EXT-ADMISSION-001",
                    "ADVISORY",
                    repo_name,
                    "pkg/admission/validator/namespacedcloudprofile.go",
                    "NamespacedCloudProfile validator missing ValidateMachineImageRef image reference validation.",
                )
            )
        if not re.search(r"\b(?:allowedMachineImageProjects|AllowedImageProjects|allowedImageProjects)\b", clean):
            findings.append(
                Finding(
                    "EXT-ADMISSION-001",
                    "ADVISORY",
                    repo_name,
                    "pkg/admission/validator/namespacedcloudprofile.go",
                    "NamespacedCloudProfile validator missing machine image project allowlist check.",
                )
            )

    return findings


def _check_ext_parentref_validation(repo_dir: Path) -> list[Finding]:
    """EXT-PARENTREF-001: Ensure Infrastructure ConfigValidator is active and enforces parent-subnet project & token_uri allowlists."""
    repo_name = "gardener-extension-provider-gdc"
    findings: list[Finding] = []

    cfg_val = repo_dir / "pkg/controller/infrastructure/configvalidator.go"
    if cfg_val.is_file():
        clean = _strip_go_comments(cfg_val.read_text(encoding="utf-8", errors="replace"))
        body = _extract_go_func_body(clean, r"\bfunc\s*\([^)]*\)\s*Validate\s*\([^)]*\)[^{]*\{")
        if body is not None and re.fullmatch(r"\s*return\s+nil\s*;?\s*", body):
            findings.append(
                Finding(
                    "EXT-PARENTREF-001",
                    "ADVISORY",
                    repo_name,
                    "pkg/controller/infrastructure/configvalidator.go",
                    "Infrastructure ConfigValidator.Validate unconditionally returns nil (no-op).",
                )
            )

    infra_files = _iter_files(repo_dir, ("pkg/controller/infrastructure/*.go",))
    infra_clean = "\n".join(
        _strip_go_comments(p.read_text(encoding="utf-8", errors="replace"))
        for p in infra_files
        if not p.name.endswith("_test.go")
    )
    if infra_clean:
        if not re.search(r"\b(?:validateParentSubnetProjects|AllowedParentSubnetProjects)\b", infra_clean):
            findings.append(
                Finding(
                    "EXT-PARENTREF-001",
                    "ADVISORY",
                    repo_name,
                    "pkg/controller/infrastructure/",
                    "Infrastructure controller/validator missing parent-subnet project authorization check.",
                )
            )
        if "ValidateTokenURIForCloudProfile" not in infra_clean:
            findings.append(
                Finding(
                    "EXT-PARENTREF-001",
                    "ADVISORY",
                    repo_name,
                    "pkg/controller/infrastructure/",
                    "Infrastructure controller/validator missing CloudProfile-scoped token_uri allowlist validation.",
                )
            )

    return findings


def _check_ext_dnsrecord_hardening(repo_dir: Path) -> list[Finding]:
    """EXT-DNS-001: Ensure collision-safe SHA-256 DNS recordset names, Cluster CloudProfile resolution, and endpoint validation."""
    repo_name = "gardener-extension-provider-gdc"
    findings: list[Finding] = []

    dns_name_go = repo_dir / "pkg/controller/dnsrecord/dns_name.go"
    if dns_name_go.is_file():
        clean = _strip_go_comments(dns_name_go.read_text(encoding="utf-8", errors="replace"))
        has_sha256 = '"crypto/sha256"' in clean and "sha256." in clean
        body = _extract_go_func_body(clean, r"\bfunc\s+GetDNSRecordSetName\s*\([^)]*\)[^{]*\{")
        uses_hash = body is not None and bool(re.search(r"(?:hash|sha256)", body, re.IGNORECASE))
        if not (has_sha256 and uses_hash):
            findings.append(
                Finding(
                    "EXT-DNS-001",
                    "ADVISORY",
                    repo_name,
                    "pkg/controller/dnsrecord/dns_name.go",
                    "GetDNSRecordSetName generates unhashed lossy ResourceRecordSet names without SHA-256 hashing.",
                )
            )

    dns_act = repo_dir / "pkg/controller/dnsrecord/actuator.go"
    if dns_act.is_file():
        clean = _strip_go_comments(dns_act.read_text(encoding="utf-8", errors="replace"))
        if re.search(
            r"\bfunc\s*\([^)]*\)\s*(?:Reconcile|Delete)\s*\([^)]*\b_\s*\*extensionscontroller\.Cluster\b",
            clean,
        ):
            findings.append(
                Finding(
                    "EXT-DNS-001",
                    "ADVISORY",
                    repo_name,
                    "pkg/controller/dnsrecord/actuator.go",
                    "DNSRecord actuator Reconcile/Delete ignores the Cluster parameter instead of resolving org config from CloudProfile.",
                )
            )
        if not re.search(r"\b(?:validateOrgClusterConfig|validateEndpointURL)\b", clean):
            findings.append(
                Finding(
                    "EXT-DNS-001",
                    "ADVISORY",
                    repo_name,
                    "pkg/controller/dnsrecord/actuator.go",
                    "DNSRecord actuator lacks endpoint/orgClusterConfig URL validation.",
                )
            )

    return findings


def _check_ext_kubeconfig_key_file(repo_dir: Path) -> list[Finding]:
    """EXT-KUBECONFIG-001: Ensure exec kubeconfigs pass --key-file= instead of --key-string= on argv."""
    repo_name = "gardener-extension-provider-gdc"
    kc_go = repo_dir / "gdc/pkg/kubeconfig/kubeconfig.go"
    if not kc_go.is_file():
        return []

    findings: list[Finding] = []
    clean = _strip_go_comments(kc_go.read_text(encoding="utf-8", errors="replace"))
    if "--key-string" in clean:
        findings.append(
            Finding(
                "EXT-KUBECONFIG-001",
                "ADVISORY",
                repo_name,
                "gdc/pkg/kubeconfig/kubeconfig.go",
                "kubeconfig.go passes service account key material via --key-string on argv; use --key-file= with a read-only Secret mount.",
            )
        )
    if "--key-file=" not in clean:
        findings.append(
            Finding(
                "EXT-KUBECONFIG-001",
                "ADVISORY",
                repo_name,
                "gdc/pkg/kubeconfig/kubeconfig.go",
                "kubeconfig.go does not configure --key-file= for exec credential plugin authentication.",
            )
        )
    return findings


def _check_ext_crd_mutator(repo_dir: Path) -> list[Finding]:
    """EXT-CRD-001: Prevent whole-CRD JSON marshaling and regex rewriting in the CRD mutator."""
    repo_name = "gardener-extension-provider-gdc"
    crd_go = repo_dir / "pkg/webhook/crd/crd.go"
    if not crd_go.is_file():
        return []

    clean = _strip_go_comments(crd_go.read_text(encoding="utf-8", errors="replace"))
    if re.search(r"\bjson\.Marshal\s*\(", clean) or re.search(r'\bregexp\.(?:Must)?Compile\b|"regexp"', clean):
        return [
            Finding(
                "EXT-CRD-001",
                "ADVISORY",
                repo_name,
                "pkg/webhook/crd/crd.go",
                "CRD mutator uses whole-CRD json.Marshal or regex rewriting instead of structured OpenAPI v3 CEL validation traversal.",
            )
        ]
    return []


def check_advisory_extension_policies(repo_dir: Path) -> list[Finding]:
    """Advisory checks tracking design-level hardening items in gardener-extension-provider-gdc."""
    repo_name = "gardener-extension-provider-gdc"
    findings: list[Finding] = []

    infra_files = _iter_files(repo_dir, ("pkg/controller/infrastructure/*.go",))
    infra_src = "\n".join(
        p.read_text(encoding="utf-8", errors="replace")
        for p in infra_files
        if not p.name.endswith("_test.go")
    )
    if infra_src and "isRootSubnetOwned" not in infra_src and "ownsChildSubnet" not in infra_src:
        findings.append(
            Finding(
                "EXT-SUBNET-001",
                "ADVISORY",
                repo_name,
                "pkg/controller/infrastructure/",
                "Subnet deletion/reuse does not yet enforce shoot ownership verification (isRootSubnetOwned/ownsChildSubnet).",
            )
        )

    bastion_files = _iter_files(repo_dir, ("pkg/controller/bastion/*.go",))
    bastion_src = "\n".join(
        p.read_text(encoding="utf-8", errors="replace")
        for p in bastion_files
        if not p.name.endswith("_test.go")
    )
    if bastion_src and "sshPort" not in bastion_src and "intstr.FromInt32(22)" not in bastion_src:
        findings.append(
            Finding(
                "EXT-BASTION-001",
                "ADVISORY",
                repo_name,
                "pkg/controller/bastion/",
                "Bastion ProjectNetworkPolicy does not yet restrict ingress to SSH (TCP/22).",
            )
        )

    findings.extend(_check_ext_rbac_least_privilege(repo_dir))
    findings.extend(_check_ext_image_pinning(repo_dir))
    findings.extend(_check_ext_backup_credentials(repo_dir))
    findings.extend(_check_ext_storage_hardening(repo_dir))
    findings.extend(_check_ext_etcd_bucket_matching(repo_dir))
    findings.extend(_check_ext_admission_validation(repo_dir))
    findings.extend(_check_ext_parentref_validation(repo_dir))
    findings.extend(_check_ext_dnsrecord_hardening(repo_dir))
    findings.extend(_check_ext_kubeconfig_key_file(repo_dir))
    findings.extend(_check_ext_crd_mutator(repo_dir))

    return findings


def check_advisory_mcm_policies(repo_dir: Path) -> list[Finding]:
    """MCM-OWNERSHIP-001: Guard against blind IsAlreadyExists swallowing, unimplemented GetMachineStatus, and unverified deletion."""
    repo_name = "machine-controller-manager-provider-gdc"
    core_go = repo_dir / "pkg/provider/core.go"
    if not core_go.is_file():
        return []

    findings: list[Finding] = []
    clean = _strip_go_comments(core_go.read_text(encoding="utf-8", errors="replace"))

    if re.search(
        r"\berr\s*!=\s*nil\s*&&\s*!\s*apierrors\.IsAlreadyExists\s*\("
        r"|!\s*apierrors\.IsAlreadyExists\s*\([^)]*\)\s*&&\s*err\s*!=\s*nil\b",
        clean,
    ):
        findings.append(
            Finding(
                "MCM-OWNERSHIP-001",
                "ADVISORY",
                repo_name,
                "pkg/provider/core.go",
                "CreateMachine helper swallows apierrors.IsAlreadyExists without verifying existing resource ownership and content.",
            )
        )

    status_body = _extract_go_func_body(clean, r"\bfunc\s*\([^)]*\)\s*GetMachineStatus\s*\([^)]*\)[^{]*\{")
    if status_body is not None and "codes.Unimplemented" in status_body:
        findings.append(
            Finding(
                "MCM-OWNERSHIP-001",
                "ADVISORY",
                repo_name,
                "pkg/provider/core.go",
                "GetMachineStatus returns codes.Unimplemented instead of verifying VM ownership and status.",
            )
        )

    delete_body = _extract_go_func_body(clean, r"\bfunc\s*\([^)]*\)\s*DeleteMachine\s*\([^)]*\)[^{]*\{")
    if delete_body is not None and not re.search(r"\bverifyVMDeleteOwnership\b|\bOwnership\b", delete_body):
        findings.append(
            Finding(
                "MCM-OWNERSHIP-001",
                "ADVISORY",
                repo_name,
                "pkg/provider/core.go",
                "DeleteMachine does not verify VM ownership before deleting VirtualMachines or sidecar resources.",
            )
        )

    return findings


def evaluate_repositories(
    *,
    src_root: Path | None = None,
    ci_repo: Path | None = None,
    run_helm_canary: bool = True,
    promote_advisory: bool = True,
) -> list[Finding]:
    findings: list[Finding] = []

    if ci_repo is not None and ci_repo.is_dir():
        findings.extend(check_tls_bypass("gardener-gdc-ci", ci_repo))
        findings.extend(check_go_tool_pinning("gardener-gdc-ci", ci_repo))
        findings.extend(check_jwt_claims("gardener-gdc-ci", ci_repo))

    if src_root is not None and src_root.is_dir():
        for repo_name in (
            "gardener-extension-provider-gdc",
            "machine-controller-manager-provider-gdc",
            "cloud-provider-gdc",
        ):
            repo_dir = src_root / repo_name
            if not repo_dir.is_dir():
                continue
            findings.extend(check_dockerfile_pinning(repo_name, repo_dir))
            findings.extend(check_tls_bypass(repo_name, repo_dir))
            findings.extend(check_go_tool_pinning(repo_name, repo_dir))
            findings.extend(check_jwt_claims(repo_name, repo_dir))
            findings.extend(check_ci_trust_boundary(repo_name, repo_dir))
            findings.extend(check_token_uri_validation(repo_name, repo_dir))

            if repo_name == "gardener-extension-provider-gdc":
                findings.extend(check_helm_quoting(repo_dir, run_helm_canary=run_helm_canary))
                findings.extend(check_terraform_permissions(repo_dir))
                findings.extend(check_ocm_sast_skip(repo_dir))
                findings.extend(check_advisory_extension_policies(repo_dir))
            elif repo_name == "machine-controller-manager-provider-gdc":
                findings.extend(check_mcm_core_hardening(repo_dir))
                findings.extend(check_advisory_mcm_policies(repo_dir))

    if promote_advisory:
        findings = [
            dataclasses.replace(f, severity="BLOCKING") if f.severity == "ADVISORY" else f
            for f in findings
        ]

    return findings


def format_markdown_rows(findings: list[Finding], checked_repos: list[str]) -> str:
    rows: list[str] = []
    for repo in checked_repos:
        repo_findings = [f for f in findings if f.repo == repo]
        blocking = [f for f in repo_findings if f.severity == "BLOCKING"]
        advisory = [f for f in repo_findings if f.severity == "ADVISORY"]
        status = "`FAIL`" if blocking else "`PASS`"
        rule_summary = ", ".join(sorted({f.rule_id for f in blocking})) if blocking else "none"
        adv_summary = ", ".join(sorted({f.rule_id for f in advisory})) if advisory else "none"
        rows.append(
            f"| `{repo}` | {len(blocking)} ({rule_summary}) | {len(advisory)} ({adv_summary}) | {status} |"
        )
    return "\n".join(rows) + ("\n" if rows else "")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--src-root", type=Path, default=None, help="Directory containing component repo checkouts.")
    parser.add_argument("--ci-repo", type=Path, default=None, help="Path to gardener-gdc-ci repository root.")
    parser.add_argument("--json-out", type=Path, default=None, help="Optional path to write JSON report.")
    parser.add_argument("--markdown-out", type=Path, default=None, help="Optional path to write summary table rows.")
    parser.add_argument("--skip-helm", action="store_true", help="Skip dynamic helm template canary checks.")
    parser.add_argument(
        "--promote-advisory",
        action=argparse.BooleanOptionalAction,
        default=(os.environ.get("PROMOTE_ADVISORY_POLICIES") or "true").lower() == "true",
        help="Treat design-level policy rules as blocking (default: true; pass --no-promote-advisory or PROMOTE_ADVISORY_POLICIES=false to downgrade to advisory warnings).",
    )
    args = parser.parse_args(argv)

    checked_repos: list[str] = []
    if args.ci_repo is not None and args.ci_repo.is_dir():
        checked_repos.append("gardener-gdc-ci")
    if args.src_root is not None and args.src_root.is_dir():
        for name in (
            "gardener-extension-provider-gdc",
            "machine-controller-manager-provider-gdc",
            "cloud-provider-gdc",
        ):
            if (args.src_root / name).is_dir():
                checked_repos.append(name)

    findings = evaluate_repositories(
        src_root=args.src_root,
        ci_repo=args.ci_repo,
        run_helm_canary=not args.skip_helm,
        promote_advisory=args.promote_advisory,
    )

    blocking = [f for f in findings if f.severity == "BLOCKING"]
    advisory = [f for f in findings if f.severity == "ADVISORY"]

    for f in blocking:
        print(f"::error::[Policy {f.rule_id}] {f.repo}/{f.path}: {f.message}", file=sys.stderr)
    for f in advisory:
        print(f"::warning::[Advisory {f.rule_id}] {f.repo}/{f.path}: {f.message}", file=sys.stderr)

    if args.json_out is not None:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "checked_repos": checked_repos,
            "blocking_count": len(blocking),
            "advisory_count": len(advisory),
            "findings": [dataclasses.asdict(f) for f in findings],
        }
        args.json_out.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

    if args.markdown_out is not None:
        args.markdown_out.parent.mkdir(parents=True, exist_ok=True)
        args.markdown_out.write_text(format_markdown_rows(findings, checked_repos), encoding="utf-8")

    print(
        f"[Policy Check] Scanned {len(checked_repos)} repo(s): "
        f"{len(blocking)} blocking finding(s), {len(advisory)} advisory finding(s)."
    )
    return 1 if blocking else 0


if __name__ == "__main__":
    sys.exit(main())
