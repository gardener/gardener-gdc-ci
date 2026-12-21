#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 Google LLC
#
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for scripts/release/helpers/policy_check.py."""

from __future__ import annotations

import contextlib
import io
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HELPERS_DIR = Path(__file__).resolve().parent
REPO_ROOT = HELPERS_DIR.parents[2]
sys.path.insert(0, str(HELPERS_DIR))

import policy_check  # noqa: E402


DIGEST_A = "a" * 64
DIGEST_B = "b" * 64


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


class PolicyCheckTest(unittest.TestCase):
    def _build_clean_src_root(self, root: Path) -> Path:
        src = root / "src"
        for repo in (
            "gardener-extension-provider-gdc",
            "machine-controller-manager-provider-gdc",
            "cloud-provider-gdc",
        ):
            r = src / repo
            _write(
                r / "Dockerfile",
                f"FROM golang:1.27.4@sha256:{DIGEST_A} AS builder\n"
                f"FROM gcr.io/distroless/static-debian13:nonroot@sha256:{DIGEST_B} AS base\n"
                "USER 65532:65532\n"
                "FROM base AS app\n"
                'ENTRYPOINT ["/app"]\n',
            )
            _write(r / "Makefile", "GOIMPORTS_VERSION := v0.53.0\n\tgo install golang.org/x/tools/cmd/goimports@$(GOIMPORTS_VERSION)\n")
            _write(
                r / ".github/workflows/integration-test.yaml",
                "on:\n  workflow_dispatch:\n    inputs:\n      pr_number:\n      head_sha:\n"
                "steps:\n  - run: git show refs/remotes/origin/main:scripts/ci-common.sh > /tmp/ci-common.sh\n",
            )
            _write(r / "scripts/ci-common.sh", "#!/usr/bin/env bash\ncurl --cacert ca.pem --proto '=https' https://example.invalid\n")
            _write(
                r / "gdc/pkg/auth/jwt.go",
                "package auth\n"
                "var claims = jwt.RegisteredClaims{ID: jti, NotBefore: nbf, ExpiresAt: jwt.NewNumericDate(now.Add(time.Hour))}\n",
            )

        ext = src / "gardener-extension-provider-gdc"
        _write(ext / "pkg/gdc/serviceaccount.go", "package gdc\nfunc validateTokenURI(rawURI string) error { return nil }\n")
        _write(
            ext / "charts/internal/machineclass/Chart.yaml",
            "apiVersion: v2\nname: machineclass\nversion: 0.1.0\n",
        )
        _write(
            ext / "charts/internal/machineclass/templates/machineclass.yaml",
            "{{- range $index, $machineClass := .Values.machineClasses }}\n"
            "apiVersion: machine.sapcloud.io/v1alpha1\nkind: MachineClass\nproviderSpec:\n"
            "  addressPoolName: {{ $machineClass.addressPoolName | quote }}\n"
            "  subnetName: {{ $machineClass.subnetName | quote }}\n"
            "  project: {{ $machineClass.project | quote }}\n"
            "  orgClusterURL: {{ $machineClass.orgClusterURL | quote }}\n"
            "  registryURL: {{ $machineClass.registryURL | quote }}\n"
            "  caData: {{ $machineClass.caData | quote }}\n"
            "  machineType: {{ $machineClass.machineType | quote }}\n"
            "{{- if $machineClass.annotations }}\n  annotations:\n{{ toYaml $machineClass.annotations | indent 4 }}\n{{- end }}\n"
            "{{- end }}\n",
        )
        _write(
            ext / "charts/internal/cloud-provider-config/Chart.yaml",
            "apiVersion: v2\nname: cloud-provider-config\nversion: 0.1.0\n",
        )
        _write(
            ext / "charts/internal/cloud-provider-config/templates/cloud-provider-config.yaml",
            "apiVersion: v1\nkind: ConfigMap\ndata:\n  cloudprovider.conf: |\n    [Global]\n"
            "    project={{ .Values.project | quote }}\n"
            "    region={{ .Values.region | quote }}\n"
            "    global-management-server-url={{ .Values.globalManagementServerURL | quote }}\n"
            "    ca={{ .Values.caData | quote }}\n"
            "    {{- range $index, $zone := .Values.zones }}\n"
            "    [zone_{{ $index }}]\n"
            "    name={{ $zone.name | quote }}\n"
            "    management-api={{ $zone.managementAPI | quote }}\n"
            "    {{- end }}\n",
        )
        _write(
            ext / "charts/internal/seed-controlplane/charts/csi-driver-controller/Chart.yaml",
            "apiVersion: v2\nname: csi-driver-controller\nversion: 0.1.0\n",
        )
        _write(
            ext / "charts/internal/seed-controlplane/charts/csi-driver-controller/templates/kvcsi-driver-config.yaml",
            "apiVersion: v1\nkind: ConfigMap\ndata:\n"
            "  infraClusterLabels: {{ .Values.infraClusterLabels | quote }}\n"
            "  infraClusterNamespace: {{ .Values.infraClusterNamespace | quote }}\n",
        )
        _write(
            ext / "gdc-sa-auth-plugin/terraform/main.tf",
            'resource "local_file" "key_json" {\n  filename = "k.json"\n  file_permission = "0600"\n}\n',
        )
        _write(ext / ".ocm/base-component.yaml", "name: github.com/gardener/gardener-extension-provider-gdc\n")
        _write(
            ext / "pkg/controller/infrastructure/actuator.go",
            "package infrastructure\n"
            "func reconcile() { _ = isRootSubnetOwned(); _ = validateParentSubnetProjects(); _ = gdc.ValidateTokenURIForCloudProfile() }\n",
        )
        _write(
            ext / "pkg/controller/infrastructure/configvalidator.go",
            "package infrastructure\n"
            "func (c *configValidator) Validate(ctx context.Context, infra *Infrastructure) field.ErrorList {\n"
            "  allErrs := validateParentSubnetProjects(infra)\n"
            "  if err := gdc.ValidateTokenURIForCloudProfile(sa.TokenURI, cp.OrgConfig); err != nil { allErrs = append(allErrs, nil) }\n"
            "  return allErrs\n"
            "}\n",
        )
        _write(
            ext / "pkg/controller/bastion/actuator.go",
            "package bastion\nvar sshPort = intstr.FromInt32(22)\n",
        )
        _write(
            ext / "charts/extension-provider/templates/rbac.yaml",
            "apiVersion: rbac.authorization.k8s.io/v1\nkind: ClusterRole\nrules:\n"
            "- apiGroups:\n  - machine.sapcloud.io\n  resources:\n  - machines\n  verbs:\n  - get\n  - list\n"
            "- apiGroups:\n  - admissionregistration.k8s.io\n  resources:\n  - mutatingwebhookconfigurations\n  verbs:\n  - create\n  - get\n"
            "- apiGroups:\n  - admissionregistration.k8s.io\n  resources:\n  - mutatingwebhookconfigurations\n"
            "  resourceNames:\n  - {{ include \"name\" . }}\n  verbs:\n  - patch\n  - update\n  - delete\n",
        )
        _write(
            ext / "charts/extension-provider/templates/rbac-runtime.yaml",
            "apiVersion: rbac.authorization.k8s.io/v1\nkind: ClusterRole\nrules:\n"
            "- apiGroups:\n  - admissionregistration.k8s.io\n  resources:\n  - mutatingwebhookconfigurations\n"
            "  resourceNames:\n  - {{ include \"name\" . }}\n  verbs:\n  - patch\n  - update\n",
        )
        _write(
            ext / "charts/internal/shoot-system-components/charts/cloud-controller-manager/templates/rbac-cloud-controller-manager.yaml",
            "apiVersion: rbac.authorization.k8s.io/v1\nkind: ClusterRoleBinding\nmetadata:\n  annotations:\n"
            '    resources.gardener.cloud/delete-on-invalid-update: "true"\n'
            "roleRef:\n  kind: ClusterRole\n  name: extensions.gardener.cloud:provider-gdch:cloud-controller-manager\n",
        )
        _write(
            ext / "charts/extension-admission/charts/application/templates/rbac.yaml",
            "apiVersion: rbac.authorization.k8s.io/v1\nkind: ClusterRole\nrules:\n"
            "- apiGroups:\n  - admissionregistration.k8s.io\n  resources:\n  - mutatingwebhookconfigurations\n  - validatingwebhookconfigurations\n"
            "  verbs:\n  - create\n  - get\n  - list\n  - watch\n"
            "- apiGroups:\n  - admissionregistration.k8s.io\n  resources:\n  - mutatingwebhookconfigurations\n  - validatingwebhookconfigurations\n"
            "  resourceNames:\n  - {{ include \"name\" . }}\n  verbs:\n  - patch\n  - update\n",
        )
        _write(
            ext / "imagevector/images.yaml",
            "images:\n"
            "  - name: cloud-controller-manager\n"
            "    repository: europe-docker.pkg.dev/gardener-project/releases/gardener/gardener-gdc-ci/cloud-controller-manager-gdch\n"
            f"    tag: v0.5.7@sha256:{DIGEST_A}\n"
            "    labels:\n"
            "      - name: gardener.cloud/cve-categorisation\n"
            "  - name: machine-controller-manager-provider-gdch\n"
            "    repository: europe-docker.pkg.dev/gardener-project/releases/gardener/gardener-gdc-ci/machine-controller-manager-provider-gdch\n"
            f"    tag: v0.5.9@sha256:{DIGEST_B}\n"
            "  - name: csi-driver\n"
            "    repository: myinstance.zone1.google.gdch.test/gardener/csi-driver\n"
            "    tag: v1\n",
        )
        _write(
            ext / "charts/extension-provider/values.yaml",
            "# Do not use :latest or 10.200.9.2:10443\n"
            "image:\n"
            "  repository: europe-docker.pkg.dev/gardener-project/releases/gardener/gardener-gdc-ci/gardener-extension-provider-gdch\n"
            "  tag: image-tag\n",
        )
        _write(
            ext / "charts/internal/seed-controlplane/charts/cloud-controller-manager/values.yaml",
            "podNetwork: 192.168.0.0/16\nimages:\n  cloud-controller-manager: image-repository:image-tag\n",
        )
        _write(
            ext / "pkg/controller/backupentry/actuator.go",
            "package backupentry\n"
            "func (a *actuator) GetETCDSecretData(_ context.Context, _ logr.Logger, _ *BackupEntry, backupSecretData map[string][]byte) (map[string][]byte, error) {\n"
            "  out := make(map[string][]byte)\n"
            "  for k, v := range backupSecretData {\n"
            "    if k == gdcconstants.ServiceAccountJSONField || k == gdcconstants.GDCHConfigJSONField { continue }\n"
            "    out[k] = v\n"
            "  }\n"
            "  return out, nil\n"
            "}\n",
        )
        _write(
            ext / "pkg/controller/backupbucket/actuator.go",
            "package backupbucket\n"
            "func update() {\n"
            '  backupSecretJSON := map[string]interface{}{"accessKeyID": "k", "endpoint": "https://s3.example"}\n'
            "  backupSecretData := map[string][]byte{gdcconstants.GDCHConfigJSONField: nil, gdcconstants.ServiceAccountJSONField: nil}\n"
            "  _, _ = backupSecretJSON, backupSecretData\n"
            "}\n",
        )
        _write(
            ext / "pkg/gdc/storage/storage.go",
            "package storage\n"
            "func GetAccessKeyAndKeyID(ctx context.Context) (*AccessKeys, error) {\n"
            "  keys, _, err := getAccessKeysFromSharedNamespace(ctx)\n"
            "  if err != nil || keys != nil { return keys, err }\n"
            "  return getAccessKeysFromProjectNamespace(ctx)\n"
            "}\n"
            "func validateOrgClusterURL(gdchConfig *OrgClusterConfig, bucketName string, isDualZone bool) error {\n"
            "  parsedURL, err := url.Parse(gdchConfig.OrgClusterURL)\n"
            "  _, _ = parsedURL, err\n"
            "  return nil\n"
            "}\n",
        )
        _write(
            ext / "pkg/webhook/utils/etcd.go",
            "package utils\n"
            "func EnsureETCDBackup(ctx context.Context, c client.Client, logger logr.Logger, etcd *Etcd) error {\n"
            '  if etcd.Spec.Backup.Store.Container == nil || *etcd.Spec.Backup.Store.Container == "" { return nil }\n'
            "  name := *etcd.Spec.Backup.Store.Container\n"
            "  _ = name\n"
            "  return nil\n"
            "}\n",
        )
        _write(
            ext / "pkg/admission/validator/shoot.go",
            "package validator\n"
            "func (s *shoot) validateNodeCIDRNotOverlap(ctx context.Context, cfg *InfrastructureConfig, shoot *Shoot) *field.Error {\n"
            "  for _, otherShoot := range shootList.Items {\n"
            "    if shoot.Namespace == otherShoot.Namespace && shoot.Name == otherShoot.Name { continue }\n"
            "    otherInfraConfig, err := DecodeInfrastructureConfig(s.lenientDecoder, otherShoot.Spec.Provider.InfrastructureConfig)\n"
            "    if err != nil { return nil }\n"
            "    _, otherCIDR, err := net.ParseCIDR(otherInfraConfig.Networks.NodeCIDR)\n"
            "    if err != nil || otherCIDR == nil { return nil }\n"
            "  }\n"
            "  return nil\n"
            "}\n",
        )
        _write(
            ext / "pkg/admission/validator/namespacedcloudprofile.go",
            "package validator\n"
            "func allowedMachineImageProjects() []string { return nil }\n"
            "func validateMachineImages() { _ = validation.ValidateMachineImageRef(v.Image, p) }\n",
        )
        _write(
            ext / "pkg/controller/dnsrecord/dns_name.go",
            'package dnsrecord\nimport "crypto/sha256"\n'
            "func dnsRecordSetHash(t, n string) string { s := sha256.Sum256([]byte(t + n)); return string(s[:]) }\n"
            "func GetDNSRecordSetName(recordType string, name string) string { return dnsRecordSetHash(recordType, name) }\n",
        )
        _write(
            ext / "pkg/controller/dnsrecord/actuator.go",
            "package dnsrecord\n"
            "func (a *actuator) Reconcile(ctx context.Context, log logr.Logger, dns *DNSRecord, cluster *extensionscontroller.Cluster) error {\n"
            "  return validateOrgClusterConfig(cfg)\n"
            "}\n"
            "func (a *actuator) Delete(ctx context.Context, log logr.Logger, dns *DNSRecord, cluster *extensionscontroller.Cluster) error {\n"
            "  return validateEndpointURL(\"url\", u)\n"
            "}\n",
        )
        _write(
            ext / "gdc/pkg/kubeconfig/kubeconfig.go",
            'package kubeconfig\nfunc Raw() string { return fmt.Sprintf("--key-file=%s", keyFilePath) }\n',
        )
        _write(
            ext / "pkg/webhook/crd/crd.go",
            'package crd\nimport "strings"\nfunc (m *mutator) Mutate() error { _ = strings.Builder{}; return nil }\n',
        )

        mcm = src / "machine-controller-manager-provider-gdc"
        _write(mcm / "pkg/spi/spi.go", "package spi\nfunc validateTokenURI(rawURI string) error { return nil }\n")
        _write(
            mcm / "pkg/provider/core.go",
            "package provider\n"
            "func renderCAInitScript(r, c string) string { return shellQuote(r) }\n"
            "func ListMachines() { if len(providerSpec.Labels) == 0 { return } }\n"
            "func (p *Provider) createMachine(ctx context.Context) error {\n"
            "  if err := c.Create(ctx, vm); err != nil {\n"
            "    if !apierrors.IsAlreadyExists(err) { return err }\n"
            "    return verifyExistingVM()\n"
            "  }\n"
            "  return nil\n"
            "}\n"
            "func (p *Provider) DeleteMachine(ctx context.Context, req *DeleteMachineRequest) (*DeleteMachineResponse, error) {\n"
            "  if err := verifyVMDeleteOwnership(req.Machine, spec, vm); err != nil { return nil, err }\n"
            "  return &DeleteMachineResponse{}, nil\n"
            "}\n"
            "func (p *Provider) GetMachineStatus(ctx context.Context, req *GetMachineStatusRequest) (*GetMachineStatusResponse, error) {\n"
            "  return &GetMachineStatusResponse{ProviderID: vm.Name}, nil\n"
            "}\n"
            "func (p *Provider) GetVolumeIDs(ctx context.Context, req *GetVolumeIDsRequest) (*GetVolumeIDsResponse, error) {\n"
            '  return &GetVolumeIDsResponse{}, status.Error(codes.Unimplemented, "")\n'
            "}\n",
        )

        ccm = src / "cloud-provider-gdc"
        _write(ccm / "pkg/cloudprovider/gdc/config.go", "package gdc\nfunc validateTokenURI(rawURI string) error { return nil }\n")
        return src

    def test_clean_fixture_has_zero_blocking_findings(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = self._build_clean_src_root(Path(tmp))
            findings = policy_check.evaluate_repositories(src_root=src, ci_repo=REPO_ROOT)
            blocking = [f for f in findings if f.severity == "BLOCKING"]
            self.assertEqual(blocking, [])

    def test_clean_fixture_has_zero_findings_even_when_advisory_promoted(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = self._build_clean_src_root(Path(tmp))
            findings = policy_check.evaluate_repositories(
                src_root=src, ci_repo=REPO_ROOT, promote_advisory=True
            )
            self.assertEqual(findings, [])

    def test_self_repo_passes_cleanly(self):
        findings = policy_check.evaluate_repositories(ci_repo=REPO_ROOT)
        blocking = [f for f in findings if f.severity == "BLOCKING"]
        self.assertEqual(blocking, [])

    def test_catches_unpinned_dockerfile_and_root_user(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = self._build_clean_src_root(Path(tmp))
            _write(src / "cloud-provider-gdc/Dockerfile", "FROM gcr.io/distroless/static-debian13:nonroot\n")
            findings = policy_check.evaluate_repositories(src_root=src, run_helm_canary=False)
            rules = [f.rule_id for f in findings if f.severity == "BLOCKING"]
            self.assertEqual(rules.count("DOCKER-PIN-001"), 2)

    def test_catches_tls_bypass_in_shell_and_go(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = self._build_clean_src_root(Path(tmp))
            _write(src / "cloud-provider-gdc/scripts/ci-common.sh", "wget --no-check-certificate https://x\ncurl -sSLk https://y\n")
            _write(src / "cloud-provider-gdc/pkg/net.go", "package pkg\nvar t = tls.Config{InsecureSkipVerify: true}\n")
            _write(src / "cloud-provider-gdc/pkg/net_test.go", "package pkg\nvar t = tls.Config{InsecureSkipVerify: true}\n")
            findings = policy_check.evaluate_repositories(src_root=src, run_helm_canary=False)
            tls_hits = [f for f in findings if f.rule_id == "TLS-BYPASS-001"]
            self.assertEqual(len(tls_hits), 3)
            self.assertTrue(all("_test.go" not in f.path for f in tls_hits))

    def test_catches_go_install_latest_and_long_jwt_ttl(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = self._build_clean_src_root(Path(tmp))
            _write(src / "cloud-provider-gdc/Makefile", "\tgo install golang.org/x/tools/cmd/goimports@latest\n")
            _write(
                src / "cloud-provider-gdc/gdc/pkg/auth/jwt.go",
                "package auth\nvar c = jwt.RegisteredClaims{ExpiresAt: jwt.NewNumericDate(now.Add(24 * time.Hour))}\n",
            )
            findings = policy_check.evaluate_repositories(src_root=src, run_helm_canary=False)
            rules = {f.rule_id for f in findings if f.severity == "BLOCKING"}
            self.assertIn("GO-TOOL-PIN-001", rules)
            self.assertIn("JWT-TTL-001", rules)

    def test_catches_unquoted_helm_templates_and_canary_breakout(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = self._build_clean_src_root(Path(tmp))
            _write(
                src / "gardener-extension-provider-gdc/charts/internal/cloud-provider-config/templates/cloud-provider-config.yaml",
                'apiVersion: v1\nkind: ConfigMap\ndata:\n  cloudprovider.conf: |\n    [Global]\n'
                '    project="{{ .Values.project }}"\n'
                "    region={{ .Values.region | quote }}\n"
                "    global-management-server-url={{ .Values.globalManagementServerURL | quote }}\n"
                "    ca={{ .Values.caData | quote }}\n"
                "    {{- range $index, $zone := .Values.zones }}\n"
                "    name={{ $zone.name | quote }}\n"
                "    management-api={{ $zone.managementAPI | quote }}\n"
                "    {{- end }}\n",
            )
            findings = policy_check.evaluate_repositories(src_root=src, run_helm_canary=True)
            helm_hits = [f for f in findings if f.rule_id == "HELM-QUOTE-001"]
            self.assertGreaterEqual(len(helm_hits), 1)
            if shutil.which("helm"):
                self.assertTrue(
                    any("broke out" in f.message or "Helm canary render failed" in f.message for f in helm_hits)
                )

    def test_catches_tf_perm_ocm_sast_ci_trust_mcm_and_token_uri(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = self._build_clean_src_root(Path(tmp))
            _write(
                src / "gardener-extension-provider-gdc/gdc-sa-auth-plugin/terraform/main.tf",
                'resource "local_file" "key_json" {\n  filename = "k.json"\n}\n',
            )
            _write(
                src / "gardener-extension-provider-gdc/.ocm/base-component.yaml",
                "labels:\n  - name: sast-scan: skipped\n",
            )
            _write(
                src / "cloud-provider-gdc/.github/workflows/integration-test.yaml",
                "on:\n  workflow_dispatch:\n    inputs:\n      pr_number:\nsteps:\n  - run: source ./scripts/ci-common.sh\n",
            )
            _write(
                src / "cloud-provider-gdc/scripts/ci-common.sh",
                'if [[ "$assoc" =~ ^(MEMBER|OWNER|COLLABORATOR)$ ]]; then return 0; fi\n',
            )
            _write(src / "machine-controller-manager-provider-gdc/pkg/provider/core.go", "package provider\nfunc ListMachines() {}\n")
            _write(src / "cloud-provider-gdc/pkg/cloudprovider/gdc/config.go", "package gdc\n")

            findings = policy_check.evaluate_repositories(src_root=src, run_helm_canary=False)
            rules = {f.rule_id for f in findings if f.severity == "BLOCKING"}
            for expected in ("TF-PERM-001", "OCM-SAST-001", "CI-TRUST-001", "MCM-INIT-001", "GDC-AUTH-URI-001"):
                self.assertIn(expected, rules)

    def test_advisory_ext_rbac_001_catches_wildcards_cluster_admin_keep_object_and_unscoped_webhooks(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = self._build_clean_src_root(Path(tmp))
            ext = src / "gardener-extension-provider-gdc"
            _write(
                ext / "charts/extension-provider/templates/rbac.yaml",
                'apiVersion: rbac.authorization.k8s.io/v1\nkind: ClusterRole\nrules:\n'
                '- apiGroups: ["machine.sapcloud.io"]\n  resources: ["*"]\n  verbs: ["*"]\n',
            )
            _write(
                ext / "charts/internal/shoot-system-components/charts/cloud-controller-manager/templates/rbac-cloud-controller-manager.yaml",
                "apiVersion: rbac.authorization.k8s.io/v1\nkind: ClusterRoleBinding\nmetadata:\n  annotations:\n"
                '    resources.gardener.cloud/keep-object: "true"\n'
                "roleRef:\n  kind: ClusterRole\n  name: cluster-admin\n",
            )
            _write(
                ext / "charts/extension-admission/charts/application/templates/rbac.yaml",
                "apiVersion: rbac.authorization.k8s.io/v1\nkind: ClusterRole\nrules:\n"
                "- apiGroups:\n  - admissionregistration.k8s.io\n  resources:\n"
                "  - mutatingwebhookconfigurations\n  - validatingwebhookconfigurations\n"
                "  verbs:\n  - get\n  - patch\n  - update\n",
            )

            findings = policy_check.evaluate_repositories(src_root=src, run_helm_canary=False)
            hits = [f for f in findings if f.rule_id == "EXT-RBAC-001"]
            self.assertEqual(len(hits), 4)
            self.assertTrue(all(f.severity == "BLOCKING" for f in hits))

    def test_advisory_ext_image_001_catches_unpinned_imagevector_latest_and_private_dev_registries(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = self._build_clean_src_root(Path(tmp))
            ext = src / "gardener-extension-provider-gdc"
            _write(
                ext / "imagevector/images.yaml",
                "images:\n"
                "  - name: cloud-controller-manager\n"
                "    repository: europe-docker.pkg.dev/gardener-project/releases/ccm\n"
                "    tag: v0.5.7\n"
                "  - name: machine-controller-manager-provider-gdch\n"
                "    repository: europe-docker.pkg.dev/gardener-project/releases/mcm\n"
                "    tag: v0.5.9@sha256:short\n",
            )
            _write(
                ext / "charts/extension-provider/values.yaml",
                "image:\n"
                "  repository: 10.200.9.2:10443/library/provider\n"
                "  tag: latest\n",
            )
            _write(
                ext / "charts/internal/shoot-system-components/charts/csi-driver-node/values.yaml",
                "images:\n"
                "  csi-driver: 192.168.1.50:5000/gardener/csi-driver:latest\n",
            )

            findings = policy_check.evaluate_repositories(src_root=src, run_helm_canary=False)
            hits = [f for f in findings if f.rule_id == "EXT-IMAGE-001"]
            self.assertEqual(len(hits), 6)
            self.assertTrue(all(f.severity == "BLOCKING" for f in hits))

    def test_advisory_ext_backup_001_catches_unstripped_etcd_secret_and_embedded_backup_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = self._build_clean_src_root(Path(tmp))
            ext = src / "gardener-extension-provider-gdc"
            _write(
                ext / "pkg/controller/backupentry/actuator.go",
                "package backupentry\n"
                "func (a *actuator) GetETCDSecretData(_ context.Context, _ logr.Logger, _ *BackupEntry, backupSecretData map[string][]byte) (map[string][]byte, error) {\n"
                "  return backupSecretData, nil\n"
                "}\n",
            )
            _write(
                ext / "pkg/controller/backupbucket/actuator.go",
                "package backupbucket\n"
                "func update() {\n"
                '  backupSecretJSON := map[string]interface{}{"accessKeyID": "k", "serviceaccount.json": sa, "gdch-config": cfg}\n'
                "  _ = backupSecretJSON\n"
                "}\n",
            )

            findings = policy_check.evaluate_repositories(src_root=src, run_helm_canary=False)
            hits = [f for f in findings if f.rule_id == "EXT-BACKUP-001"]
            self.assertEqual(len(hits), 2)
            self.assertTrue(all(f.severity == "BLOCKING" for f in hits))

            # Partial stripping (missing gdch-config) should still be caught
            _write(
                ext / "pkg/controller/backupentry/actuator.go",
                "package backupentry\n"
                "func (a *actuator) GetETCDSecretData(_ context.Context, _ logr.Logger, _ *BackupEntry, backupSecretData map[string][]byte) (map[string][]byte, error) {\n"
                "  out := map[string][]byte{}\n"
                "  for k, v := range backupSecretData { if k == gdcconstants.ServiceAccountJSONField { continue }; out[k] = v }\n"
                "  return out, nil\n"
                "}\n",
            )
            partial_hits = [
                f for f in policy_check.evaluate_repositories(src_root=src, run_helm_canary=False)
                if f.rule_id == "EXT-BACKUP-001"
            ]
            self.assertEqual(len(partial_hits), 2)

    def test_advisory_ext_storage_001_catches_contains_url_check_and_project_before_shared(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = self._build_clean_src_root(Path(tmp))
            ext = src / "gardener-extension-provider-gdc"
            _write(
                ext / "pkg/gdc/storage/storage.go",
                "package storage\n"
                "func GetAccessKeyAndKeyID(ctx context.Context) (*AccessKeys, error) {\n"
                "  keys, err := getAccessKeysFromProjectNamespace(ctx)\n"
                "  if err == nil && keys != nil { return keys, nil }\n"
                "  return getAccessKeysFromSharedNamespace(ctx)\n"
                "}\n"
                "func validateOrgClusterURL(gdchConfig *OrgClusterConfig, bucketName string, isDualZone bool) error {\n"
                '  if !strings.Contains(gdchConfig.OrgClusterURL, "global-api") { return errors.New("bad") }\n'
                "  return nil\n"
                "}\n",
            )

            findings = policy_check.evaluate_repositories(src_root=src, run_helm_canary=False)
            hits = [f for f in findings if f.rule_id == "EXT-STORAGE-001"]
            self.assertEqual(len(hits), 2)
            self.assertTrue(all(f.severity == "BLOCKING" for f in hits))

    def test_advisory_ext_etcd_001_catches_either_contains_and_unchecked_container_deref(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = self._build_clean_src_root(Path(tmp))
            ext = src / "gardener-extension-provider-gdc"
            _write(
                ext / "pkg/webhook/utils/etcd.go",
                "package utils\n"
                "func EnsureETCDBackup(ctx context.Context, c client.Client, logger logr.Logger, etcd *Etcd) error {\n"
                "  name := *etcd.Spec.Backup.Store.Container\n"
                "  if eitherContains(bucket.Name, name) { return nil }\n"
                "  return nil\n"
                "}\n"
                "func eitherContains(a, b string) bool { return strings.Contains(a, b) }\n",
            )

            findings = policy_check.evaluate_repositories(src_root=src, run_helm_canary=False)
            hits = [f for f in findings if f.rule_id == "EXT-ETCD-001"]
            self.assertEqual(len(hits), 2)
            self.assertTrue(all(f.severity == "BLOCKING" for f in hits))

    def test_advisory_ext_admission_001_catches_shoot_cidr_and_ncp_validation_gaps(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = self._build_clean_src_root(Path(tmp))
            ext = src / "gardener-extension-provider-gdc"
            _write(
                ext / "pkg/admission/validator/shoot.go",
                "package validator\n"
                "func (s *shoot) validateNodeCIDRNotOverlap(ctx context.Context, cfg *InfrastructureConfig, shoot *Shoot) *field.Error {\n"
                "  shootName := shoot.Name\n"
                "  for _, otherShoot := range shootList.Items {\n"
                "    if shootName == otherShoot.Name { continue }\n"
                "    otherInfraConfig, _ := DecodeInfrastructureConfig(s.decoder, otherShoot.Spec.Provider.InfrastructureConfig)\n"
                "    _, otherCIDR, _ := net.ParseCIDR(otherInfraConfig.Networks.NodeCIDR)\n"
                "    _ = otherCIDR\n"
                "  }\n"
                "  return nil\n"
                "}\n",
            )
            _write(
                ext / "pkg/admission/validator/namespacedcloudprofile.go",
                "package validator\nfunc validateMachineImages() {}\n",
            )

            findings = policy_check.evaluate_repositories(src_root=src, run_helm_canary=False)
            hits = [f for f in findings if f.rule_id == "EXT-ADMISSION-001"]
            self.assertEqual(len(hits), 5)
            self.assertTrue(all(f.severity == "BLOCKING" for f in hits))

    def test_advisory_ext_parentref_001_catches_noop_validator_and_missing_parent_subnet_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = self._build_clean_src_root(Path(tmp))
            ext = src / "gardener-extension-provider-gdc"
            _write(
                ext / "pkg/controller/infrastructure/configvalidator.go",
                "package infrastructure\n"
                "func (c *configValidator) Validate(ctx context.Context, infra *Infrastructure) field.ErrorList {\n"
                "  return nil\n"
                "}\n",
            )
            _write(
                ext / "pkg/controller/infrastructure/actuator.go",
                "package infrastructure\nfunc reconcile() { _ = isRootSubnetOwned() }\n",
            )

            findings = policy_check.evaluate_repositories(src_root=src, run_helm_canary=False)
            hits = [f for f in findings if f.rule_id == "EXT-PARENTREF-001"]
            self.assertEqual(len(hits), 3)
            self.assertTrue(all(f.severity == "BLOCKING" for f in hits))

    def test_advisory_ext_dns_001_catches_unhashed_names_ignored_cluster_and_missing_endpoint_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = self._build_clean_src_root(Path(tmp))
            ext = src / "gardener-extension-provider-gdc"
            _write(
                ext / "pkg/controller/dnsrecord/dns_name.go",
                "package dnsrecord\n"
                'func GetDNSRecordSetName(recordType string, name string) string { return recordType + "-" + name }\n',
            )
            _write(
                ext / "pkg/controller/dnsrecord/actuator.go",
                "package dnsrecord\n"
                "func (a *actuator) Reconcile(ctx context.Context, log logr.Logger, dns *DNSRecord, _ *extensionscontroller.Cluster) error { return nil }\n"
                "func (a *actuator) Delete(ctx context.Context, log logr.Logger, dns *DNSRecord, _ *extensionscontroller.Cluster) error { return nil }\n",
            )

            findings = policy_check.evaluate_repositories(src_root=src, run_helm_canary=False)
            hits = [f for f in findings if f.rule_id == "EXT-DNS-001"]
            self.assertEqual(len(hits), 3)
            self.assertTrue(all(f.severity == "BLOCKING" for f in hits))

    def test_advisory_ext_kubeconfig_001_catches_key_string_and_missing_key_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = self._build_clean_src_root(Path(tmp))
            ext = src / "gardener-extension-provider-gdc"
            _write(
                ext / "gdc/pkg/kubeconfig/kubeconfig.go",
                'package kubeconfig\nfunc Raw() string { return fmt.Sprintf("--key-string=%s", encoded) }\n',
            )

            findings = policy_check.evaluate_repositories(src_root=src, run_helm_canary=False)
            hits = [f for f in findings if f.rule_id == "EXT-KUBECONFIG-001"]
            self.assertEqual(len(hits), 2)
            self.assertTrue(all(f.severity == "BLOCKING" for f in hits))

    def test_advisory_ext_crd_001_catches_json_marshal_and_regex_rewriting(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = self._build_clean_src_root(Path(tmp))
            ext = src / "gardener-extension-provider-gdc"
            _write(
                ext / "pkg/webhook/crd/crd.go",
                'package crd\nimport ("encoding/json"; "regexp")\n'
                "func (m *mutator) Mutate() error {\n"
                "  data, _ := json.Marshal(crd)\n"
                '  _ = regexp.MustCompile(`\\.namespace\\b`).ReplaceAllString(string(data), ".__namespace__")\n'
                "  return nil\n"
                "}\n",
            )

            findings = policy_check.evaluate_repositories(src_root=src, run_helm_canary=False)
            hits = [f for f in findings if f.rule_id == "EXT-CRD-001"]
            self.assertEqual(len(hits), 1)
            self.assertEqual(hits[0].severity, "BLOCKING")

    def test_advisory_mcm_ownership_001_catches_blind_already_exists_unimplemented_status_and_unverified_delete(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = self._build_clean_src_root(Path(tmp))
            mcm = src / "machine-controller-manager-provider-gdc"
            _write(
                mcm / "pkg/provider/core.go",
                "package provider\n"
                "func renderCAInitScript(r, c string) string { return shellQuote(r) }\n"
                "func ListMachines() { if len(providerSpec.Labels) == 0 { return } }\n"
                "func (p *Provider) createMachine(ctx context.Context) error {\n"
                "  if err := c.Create(ctx, vm); err != nil && !apierrors.IsAlreadyExists(err) { return err }\n"
                "  return nil\n"
                "}\n"
                "func (p *Provider) DeleteMachine(ctx context.Context, req *DeleteMachineRequest) (*DeleteMachineResponse, error) {\n"
                "  _ = kubeClient.Delete(ctx, vm)\n"
                "  return &DeleteMachineResponse{}, nil\n"
                "}\n"
                "func (p *Provider) GetMachineStatus(ctx context.Context, req *GetMachineStatusRequest) (*GetMachineStatusResponse, error) {\n"
                '  return &GetMachineStatusResponse{}, status.Error(codes.Unimplemented, "")\n'
                "}\n",
            )

            findings = policy_check.evaluate_repositories(src_root=src, run_helm_canary=False)
            hits = [f for f in findings if f.rule_id == "MCM-OWNERSHIP-001"]
            self.assertEqual(len(hits), 3)
            self.assertTrue(all(f.severity == "BLOCKING" for f in hits))

    def test_promote_advisory_turns_phase2_rules_blocking_in_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = self._build_clean_src_root(Path(tmp))
            _write(
                src / "gardener-extension-provider-gdc/gdc/pkg/kubeconfig/kubeconfig.go",
                'package kubeconfig\nfunc Raw() string { return fmt.Sprintf("--key-string=%s", encoded) }\n',
            )
            _write(
                src / "machine-controller-manager-provider-gdc/pkg/provider/core.go",
                "package provider\n"
                "func renderCAInitScript(r, c string) string { return shellQuote(r) }\n"
                "func ListMachines() { if len(providerSpec.Labels) == 0 { return } }\n"
                "func (p *Provider) GetMachineStatus(ctx context.Context, req *GetMachineStatusRequest) (*GetMachineStatusResponse, error) {\n"
                '  return &GetMachineStatusResponse{}, status.Error(codes.Unimplemented, "")\n'
                "}\n",
            )

            # Default mode (unset env): design-level rules are blocking, exit code 1
            out_default, err_default = io.StringIO(), io.StringIO()
            env_without_toggle = {k: v for k, v in os.environ.items() if k != "PROMOTE_ADVISORY_POLICIES"}
            with mock.patch.dict(os.environ, env_without_toggle, clear=True):
                with contextlib.redirect_stdout(out_default), contextlib.redirect_stderr(err_default):
                    rc_default = policy_check.main(["--src-root", str(src), "--skip-helm"])
            self.assertEqual(rc_default, 1)
            self.assertIn("::error::[Policy EXT-KUBECONFIG-001]", err_default.getvalue())
            self.assertIn("::error::[Policy MCM-OWNERSHIP-001]", err_default.getvalue())

            # Explicit downgrade via PROMOTE_ADVISORY_POLICIES=false env var: advisory warnings only, exit code 0
            out_adv, err_adv = io.StringIO(), io.StringIO()
            with mock.patch.dict(os.environ, {"PROMOTE_ADVISORY_POLICIES": "false"}):
                with contextlib.redirect_stdout(out_adv), contextlib.redirect_stderr(err_adv):
                    rc_advisory = policy_check.main(["--src-root", str(src), "--skip-helm"])
            self.assertEqual(rc_advisory, 0)
            self.assertIn("::warning::[Advisory EXT-KUBECONFIG-001]", err_adv.getvalue())
            self.assertIn("::warning::[Advisory MCM-OWNERSHIP-001]", err_adv.getvalue())
            self.assertNotIn("::error::", err_adv.getvalue())

            # Explicit downgrade via --no-promote-advisory CLI flag: advisory warnings only, exit code 0
            out_no_prom, err_no_prom = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out_no_prom), contextlib.redirect_stderr(err_no_prom):
                rc_no_prom = policy_check.main(["--src-root", str(src), "--skip-helm", "--no-promote-advisory"])
            self.assertEqual(rc_no_prom, 0)
            self.assertIn("::warning::[Advisory EXT-KUBECONFIG-001]", err_no_prom.getvalue())
            self.assertNotIn("::error::", err_no_prom.getvalue())

            # Explicit promoted mode via CLI flag overrides PROMOTE_ADVISORY_POLICIES=false: exit code 1
            out_prom, err_prom = io.StringIO(), io.StringIO()
            with mock.patch.dict(os.environ, {"PROMOTE_ADVISORY_POLICIES": "false"}):
                with contextlib.redirect_stdout(out_prom), contextlib.redirect_stderr(err_prom):
                    rc_promoted = policy_check.main(["--src-root", str(src), "--skip-helm", "--promote-advisory"])
            self.assertEqual(rc_promoted, 1)
            self.assertIn("::error::[Policy EXT-KUBECONFIG-001]", err_prom.getvalue())
            self.assertIn("::error::[Policy MCM-OWNERSHIP-001]", err_prom.getvalue())

            # Explicit PROMOTE_ADVISORY_POLICIES=true env var: exit code 1
            out_env, err_env = io.StringIO(), io.StringIO()
            with mock.patch.dict(os.environ, {"PROMOTE_ADVISORY_POLICIES": "true"}):
                with contextlib.redirect_stdout(out_env), contextlib.redirect_stderr(err_env):
                    rc_env = policy_check.main(["--src-root", str(src), "--skip-helm"])
            self.assertEqual(rc_env, 1)
            self.assertIn("::error::[Policy MCM-OWNERSHIP-001]", err_env.getvalue())


if __name__ == "__main__":
    unittest.main()
