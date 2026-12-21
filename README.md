# Gardener GDC CI & Release Pipeline (`gardener-gdc-ci`)

[![Release Pipeline](https://github.com/gardener/gardener-gdc-ci/actions/workflows/release-pipeline.yaml/badge.svg)](https://github.com/gardener/gardener-gdc-ci/actions/workflows/release-pipeline.yaml)
[![CI](https://github.com/gardener/gardener-gdc-ci/actions/workflows/ci.yaml/badge.svg)](https://github.com/gardener/gardener-gdc-ci/actions/workflows/ci.yaml)

## Goal

`gardener-gdc-ci` is the end-to-end qualification and release certification pipeline for Gardener on Google Distributed Cloud (GDC) air-gapped. Its goal is to ensure that all GDC Gardener provider components work together as a verified stack before promoting container images and Helm charts to the Gardener artifact registry and cutting official SemVer releases.

## What It Does

The pipeline qualifies the following source repositories together in a live GDC Staging environment:

- [`gardener/gardener-extension-provider-gdc`](https://github.com/gardener/gardener-extension-provider-gdc)
- [`gardener/machine-controller-manager-provider-gdc`](https://github.com/gardener/machine-controller-manager-provider-gdc)
- [`GoogleCloudPlatform/cloud-provider-gdc`](https://github.com/GoogleCloudPlatform/cloud-provider-gdc)
- [`gardener/external-dns-management`](https://github.com/gardener/external-dns-management)

Each pipeline run executes the following end-to-end qualification flow:

1. **Build Candidate Artifacts**: Builds container images and OCI Helm charts from the target Git refs of each component repository.
2. **Deploy Gardener Control Plane & Seed**: Deploys a Virtual Garden control plane and registers a GDC Seed cluster (`gardenlet`).
3. **Provision & Validate Tenant Shoot Cluster**: Provisions a tenant Shoot cluster on GDC and executes functional test suites (worker scaling, persistent storage, pod/node networking, load balancers, DNS lifecycle, and etcd backup/restore) followed by the CNCF Kubernetes Conformance suite (`sonobuoy`).
4. **Teardown Environment**: Cleans up all Shoot, Seed, and Virtual Garden test resources (capturing diagnostic snapshots automatically if any stage fails).
5. **Publish Certified Artifacts & Tag Releases**: Promotes verified images and Helm charts to the Gardener registry (`snapshots` or `releases`) and, on official release runs, creates the Git release tags and bumps component `VERSION` files to the next `-dev` version.
6. **Build and Publish an OCM Component Descriptor**: Publishes a descriptor for the certified GDC bundle, including its OCI images, Helm charts, tested source commits, and certification labels.

---

## How to Trigger the Pipeline

The **[Gardener GDC Release Pipeline](https://github.com/gardener/gardener-gdc-ci/actions/workflows/release-pipeline.yaml)** runs only on merged code on `main` (the `gdc-staging` environment is restricted to `main`; Pull Requests are validated by the `CI` workflow). It runs automatically on a schedule and can also be triggered on demand from `main` by approved Google and SAP maintainers listed in [`OWNERS_ALIASES`](OWNERS_ALIASES) / [`CODEOWNERS`](CODEOWNERS).

### 1. Automated Schedules
- **Nightly Snapshot (`snapshot` mode)**: Runs automatically every weeknight (**Monday–Friday at `02:00 PST` / `10:00 UTC`**) against the default branches of all component repositories.
- **Biweekly Official Release (`release` mode)**: Uses the **same `02:00 PST` schedule once every two weeks on Wednesday** (even Unix epoch weeks) with `next_version=bump-patch`. On that Wednesday the scheduled run *is* the release — no separate snapshot runs that day, so the two never compete for GDC staging.

### 2. GitHub Actions UI (`workflow_dispatch`)
Navigate to **[Actions → Gardener GDC Release Pipeline](https://github.com/gardener/gardener-gdc-ci/actions/workflows/release-pipeline.yaml)**, click **Run workflow** on branch `main`, and configure the desired inputs:

| Input | Default | Description |
| :--- | :--- | :--- |
| `release_mode` | `snapshot` | Execution mode: `snapshot` (nightly/pre-release) or `release` (official SemVer release). Must be run from `main`. |
| `next_version` | `bump-patch` | Next `-dev` version bump after a successful official release (`bump-patch`, `bump-minor`, `bump-major`, or `noop`) |
| `extension_gdc_ref` | `main` | Git ref (branch, tag, or SHA) for `gardener/gardener-extension-provider-gdc` |
| `mcm_provider_gdc_ref` | `main` | Git ref (branch, tag, or SHA) for `gardener/machine-controller-manager-provider-gdc` |
| `external_dns_ref` | `master` | Git ref (branch, tag, or SHA) for `gardener/external-dns-management` |
| `cloud_provider_gdc_ref` | `main` | Git ref (branch, tag, or SHA) for `GoogleCloudPlatform/cloud-provider-gdc` |
| `skip_conformance` | `false` | Skip the Sonobuoy CNCF conformance suite for faster validation runs |
| `publish_to_public_registry` | `true` | Publish certified artifacts to the Gardener registry on success |
| `enforce_security_gate` | `true` | Enforce the Stage 1b blocking security gate on manual runs (always enforced on scheduled runs) |

#### Automated Security Gate (Stage 1b)
After candidate artifacts are built and pushed to GHCR, Stage 1b scans the target refs before any deployment or publication:
- **Source SAST (`gosec`)**: fails on any unsuppressed finding across `gardener-extension-provider-gdc`, `machine-controller-manager-provider-gdc`, and `cloud-provider-gdc`.
- **Go Vulnerability Reachability (`govulncheck`)**: fails on any called vulnerable symbol across production packages in the three GDC component repositories.
- **Container Images (`trivy image --scanners vuln,secret --ignore-unfixed`)**: fails on any fixable `CRITICAL`, `HIGH`, or `MEDIUM` CVE in the four GDC images, any fixable `CRITICAL` or `HIGH` CVE in `external-dnsman2-gdch`, or any detected secret.
- **Helm Charts & Dockerfiles (`trivy config`)**: fails on any `CRITICAL` or `HIGH` misconfiguration in the rendered extension charts (`extension-provider`, `extension-admission/charts/application`, `extension-admission/charts/runtime`, `charts/internal/seed-controlplane/charts/cloud-controller-manager`) or the three GDC `Dockerfile`s.
- **Security Policy & Regression Guards (`scripts/release/helpers/policy_check.py`)**: fails on regressions across all four repositories, including unpinned external `Dockerfile` base images or root runtime users (`DOCKER-PIN-001`), TLS verification bypass flags or `InsecureSkipVerify: true` (`TLS-BYPASS-001`), floating `go install ...@latest` (`GO-TOOL-PIN-001`), long-lived STS assertion JWTs or missing `jti`/`nbf` claims (`JWT-TTL-001`), unquoted/injectable Helm templates including live `helm template` canary rendering (`HELM-QUOTE-001`), insecure Terraform credential file modes (`TF-PERM-001`), OCM SAST skip labels (`OCM-SAST-001`), presubmit CI trust-boundary fallbacks (`CI-TRUST-001`), MCM CA-init shell-quoting or empty-label `ListMachines` regressions (`MCM-INIT-001`), and missing `token_uri` validation (`GDC-AUTH-URI-001`). Additional design-level hardening checks are also enforced as blocking by default (can be downgraded to advisory warnings via `PROMOTE_ADVISORY_POLICIES=false` or `--no-promote-advisory` when scanning older branches): shoot subnet ownership (`EXT-SUBNET-001`), SSH-only bastion ingress (`EXT-BASTION-001`), least-privilege RBAC across provider, admission, and shoot CCM charts (`EXT-RBAC-001`), digest-pinned release images and clean chart values without `:latest` or RFC1918 dev registries (`EXT-IMAGE-001`), shoot ETCD backup credential stripping (`EXT-BACKUP-001`), parsed HTTPS `OrgClusterURL` validation and shared-namespace access-key precedence (`EXT-STORAGE-001`), exact ETCD backup bucket matching and nil-safe container checks (`EXT-ETCD-001`), namespace-aware shoot CIDR overlap and `NamespacedCloudProfile` image/project validation (`EXT-ADMISSION-001`), active infrastructure `ConfigValidator` with parent-subnet project and `token_uri` allowlist enforcement (`EXT-PARENTREF-001`), SHA-256 DNS recordset naming and CloudProfile endpoint resolution (`EXT-DNS-001`), `--key-file=` exec kubeconfig authentication (`EXT-KUBECONFIG-001`), structured CRD CEL validation mutation (`EXT-CRD-001`), and MCM VM/disk/secret ownership verification plus `GetMachineStatus` (`MCM-OWNERSHIP-001`).

Scheduled runs (including the biweekly official release) always enforce the gate. Manual runs from `main` enforce it by default and can bypass findings only by setting `enforce_security_gate=false` (scanner or missing-source errors still record as gate failures). The component repositories must pass these scans on the refs the pipeline builds.

### 3. GitHub CLI (`gh`)
```bash
# Trigger a snapshot qualification run
gh workflow run release-pipeline.yaml \
  --repo gardener/gardener-gdc-ci \
  --ref main \
  -f release_mode=snapshot

# Trigger an official SemVer release and bump patch version to next -dev
gh workflow run release-pipeline.yaml \
  --repo gardener/gardener-gdc-ci \
  --ref main \
  -f release_mode=release \
  -f next_version=bump-patch
```

---

## Monitoring & Release Dashboard

- **Release Pipeline Dashboard ([`https://gardener.github.io/gardener-gdc-ci/`](https://gardener.github.io/gardener-gdc-ci/))**: Displays pass rates, latest certified versions, stage-by-stage status badges, component commit SHAs, and historical run results.
- **GitHub Actions Job Summary**: Every workflow run publishes a summary table under the run's **Summary** tab with stage outcomes, component SHAs, artifact versions, and target registries.
- **Local Release Pipeline CLI ([`release-pipeline/README.md`](./release-pipeline/README.md))**: Provides `./release-pipeline/cli.sh` for inspecting active release test jobs and cluster pool availability, refreshing kubeconfigs into `/tmp/kubeconfigs/`, and manually tearing down active test environments.

---

## Produced Artifacts & Versioning

Artifact versions are derived from the root `VERSION` file in each component repository (`v0.5.3-dev` in the GDC repositories; `v0.53.0-dev` in `external-dns-management`):

- **`snapshot` Mode (Nightly / Pre-Release):**
  - Uses `<VERSION>-<short_sha>` (for example, `v0.5.3-dev-8e432a2`, and `0.5.3-dev-8e432a2` with the leading `v` stripped for Helm charts).
  - Publishes to **`europe-docker.pkg.dev/gardener-project/snapshots/gardener/gardener-gdc-ci`**.
- **`release` Mode (Official Release):**
  - Strips `-dev` from `VERSION` (for example, `v0.5.3`, and `0.5.3` for Helm charts) for GDC repositories that have code changes since their last published release tag.
  - Publishes to **`europe-docker.pkg.dev/gardener-project/releases/gardener/gardener-gdc-ci`**, creates the corresponding Git release tag and GitHub Release on changed GDC repositories, and bumps their `VERSION` file according to `next_version`.
  - Pins the images in the extension's `imagevector/images.yaml` by SHA256 digest (`<tag>@sha256:<digest>`): `cloud-controller-manager` and `machine-controller-manager-provider-gdch` to the images this run published, and the CSI images to the tags and digests that ran in the tested Shoot. For CSI images only the tag is written; their repositories stay as listed in `imagevector/images.yaml`.

### Published Container Images & Helm Charts

| Artifact Name | Type | Source Repository | `snapshot` Version | `release` Version |
| :--- | :--- | :--- | :--- | :--- |
| `gardener-extension-provider-gdch` | Image | `gardener/gardener-extension-provider-gdc` | `<VERSION>-<ext_sha>` (e.g. `v0.5.3-dev-8e432a2`) | `${VERSION%-dev}` (e.g. `v0.5.3`) |
| `gardener-extension-admission-gdch` | Image | `gardener/gardener-extension-provider-gdc` | `<VERSION>-<ext_sha>` (e.g. `v0.5.3-dev-8e432a2`) | `${VERSION%-dev}` (e.g. `v0.5.3`) |
| `machine-controller-manager-provider-gdch` | Image | `gardener/machine-controller-manager-provider-gdc` | `<VERSION>-<mcm_sha>` (e.g. `v0.5.3-dev-3f9a1c4`) | `${VERSION%-dev}` (e.g. `v0.5.3`) |
| `cloud-controller-manager-gdch` | Image | `GoogleCloudPlatform/cloud-provider-gdc` | `<VERSION>-<ccm_sha>` (e.g. `v0.5.3-dev-7b2d4e1`) | `${VERSION%-dev}` (e.g. `v0.5.3`) |
| `external-dnsman2-gdch` | Image | `gardener/external-dns-management` | `<VERSION>-<dns_sha>` (e.g. `v0.53.0-dev-a1b2c3d`) | `${VERSION%-dev}` (e.g. `v0.53.0`) |
| `gardener-extension-provider-gdch-helm` | Helm Chart | `gardener/gardener-extension-provider-gdc` | `${VERSION#v}-<ext_sha>` (e.g. `0.5.3-dev-8e432a2`) | `${RELEASE_VER#v}` (e.g. `0.5.3`) |
| `admission-gdch-application-helm` | Helm Chart | `gardener/gardener-extension-provider-gdc` | `${VERSION#v}-<ext_sha>` (e.g. `0.5.3-dev-8e432a2`) | `${RELEASE_VER#v}` (e.g. `0.5.3`) |
| `admission-gdch-runtime-helm` | Helm Chart | `gardener/gardener-extension-provider-gdc` | `${VERSION#v}-<ext_sha>` (e.g. `0.5.3-dev-8e432a2`) | `${RELEASE_VER#v}` (e.g. `0.5.3`) |

### OCM Component Descriptor & Security Attestations

After successful public promotion, the pipeline publishes the certified extension as the OCM component `github.com/gardener/gardener-extension-provider-gdc:<release-version>`:

- **Base Definition & Source Commits**: The tested extension checkout must contain `.ocm/base-component.yaml`, which supplies the base component metadata. The published descriptor records the tested extension, MCM, and CCM source commits.
- **Component Resources & Image Vector**:
  - The provider and admission container images and Helm charts are included as local OCM resources.
  - MCM and CCM metadata (`sourceRepository`, labels, and `targetVersion`) is derived from `imagevector/images.yaml` in the tested extension checkout, with image references and versions replaced by the certified artifacts.
  - CSI images are excluded because their registries are currently inaccessible.
  - The `external-dns` artifact is used during certification testing but is not part of the extension component vector.
- **SAST (`gosec`) Verification**: On official extension releases, `gosec` runs as a blocking gate before the extension release images are built, and its report is attached to the component descriptor. The main-source SAST skip label is included only when that report is attached, even if the extension's base definition declares it unconditionally.
- **Retention & Immutability**: Official release descriptors are preserved on subsequent no-change runs. Newly generated descriptors are also uploaded as the `gdc-component-descriptor` workflow artifact.
