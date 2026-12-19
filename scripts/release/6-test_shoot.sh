#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 Google LLC
#
# SPDX-License-Identifier: Apache-2.0

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/release/helpers/constants.sh
source "${SCRIPT_DIR}/helpers/constants.sh"
# shellcheck source=scripts/release/helpers/capture_snapshot.sh
source "${SCRIPT_DIR}/helpers/capture_snapshot.sh"
# shellcheck source=scripts/ci-common.sh
source "${REPO_ROOT}/scripts/ci-common.sh"

echo "=== Stage 6: Run Shoot Functional & CNCF Conformance Test Suites ==="

GARDENER_ARTIFACTS_VERSION="$(yq -r '.gardenerArtifactsVersion' "${RELEASE_METADATA_FILE}")"
MCM_PROVIDER_GDC_ARTIFACTS_VERSION="$(yq -r '.mcmProviderGDCArtifactsVersion // .gardenerArtifactsVersion' "${RELEASE_METADATA_FILE}")"
CLOUD_PROVIDER_GDC_ARTIFACTS_VERSION="$(yq -r '.cloudProviderGDCArtifactsVersion // .gardenerArtifactsVersion' "${RELEASE_METADATA_FILE}")"
RELEASE_MODE="${RELEASE_MODE:-$(yq -r '.releaseMode // "snapshot"' "${RELEASE_METADATA_FILE}")}"
EXT_NEEDS_RELEASE="$(yq -r '.components.gardenerExtensionProviderGDC.needsRelease != false' "${RELEASE_METADATA_FILE}")"
SKIP_CONFORMANCE="${SKIP_CONFORMANCE:-false}"

verify_candidate_images() {
  local phase="$1"
  echo "--- Verifying running candidate component images (${phase}) ---"
  if ! go test -v -timeout=10m "${REPO_ROOT}/integration/release/candidateimages" \
    -args \
    --release-configuration-file-path="${UPDATED_PIPELINE_CONFIG_FILE}" \
    --gardener-artifacts-version="${GARDENER_ARTIFACTS_VERSION}" \
    --mcm-artifacts-version="${MCM_PROVIDER_GDC_ARTIFACTS_VERSION}" \
    --ccm-artifacts-version="${CLOUD_PROVIDER_GDC_ARTIFACTS_VERSION}"; then
    echo "::error::Candidate component image verification (${phase}) failed."
    capture_snapshot "6-test-shoot"
    exit 1
  fi
}

# Verify candidate component images before running Shoot suites (fail fast on stale builds).
verify_candidate_images "pre-test"

# Ensure Sonobuoy CLI is installed for conformance testing
if [[ "${SKIP_CONFORMANCE}" != "true" ]]; then
  install_sonobuoy_cli
fi

SUITES=(
  "shootscaling:40m"
  "storage:60m"
  "networking:30m"
  # TestLoadBalancerServiceLifecycle runs sequential setup + cross-project VM tests (~18-20m)
  # before parallel ELB<->ILB conversion subtests poll external connectivity (12m timeout).
  # Use 45m so `go test` never panics at 30m0s and skips `t.Cleanup()` subnet deletion.
  "loadbalancer:45m"
  "dns:30m"
  "etcdbackup:30m"
)

FAILED_SUITES=()

for entry in "${SUITES[@]}"; do
  suite="${entry%%:*}"
  timeout="${entry##*:}"
  echo "--- Running Shoot E2E Suite: ${suite} (timeout=${timeout}) ---"
  if ! go test -v -timeout="${timeout}" "${REPO_ROOT}/integration/release/${suite}" \
    -args \
    --release-configuration-file-path="${UPDATED_PIPELINE_CONFIG_FILE}" \
    --gardener-artifacts-version="${GARDENER_ARTIFACTS_VERSION}"; then
    echo "Warning: Shoot test suite '${suite}' failed on first attempt. Retrying after 30s..."
    sleep 30
    if ! go test -v -timeout="${timeout}" "${REPO_ROOT}/integration/release/${suite}" \
      -args \
      --release-configuration-file-path="${UPDATED_PIPELINE_CONFIG_FILE}" \
      --gardener-artifacts-version="${GARDENER_ARTIFACTS_VERSION}"; then
      echo "::error::Shoot test suite '${suite}' failed."
      FAILED_SUITES+=("${suite}")
    fi
  fi
done

if [[ "${SKIP_CONFORMANCE}" != "true" ]]; then
  echo "--- Running CNCF Kubernetes Conformance Suite (Sonobuoy) ---"
  if ! go test -v -timeout=120m "${REPO_ROOT}/integration/release/conformance" \
    -args \
    --release-configuration-file-path="${UPDATED_PIPELINE_CONFIG_FILE}" \
    --gardener-artifacts-version="${GARDENER_ARTIFACTS_VERSION}"; then
    echo "Warning: Shoot test suite 'conformance' failed on first attempt. Retrying after 30s..."
    sleep 30
    if ! go test -v -timeout=120m "${REPO_ROOT}/integration/release/conformance" \
      -args \
      --release-configuration-file-path="${UPDATED_PIPELINE_CONFIG_FILE}" \
      --gardener-artifacts-version="${GARDENER_ARTIFACTS_VERSION}"; then
      echo "::error::Shoot test suite 'conformance' failed."
      FAILED_SUITES+=("conformance")
    fi
  fi
fi

if [[ "${#FAILED_SUITES[@]}" -gt 0 ]]; then
  echo "::error::Failed Shoot E2E suites: ${FAILED_SUITES[*]}"
  capture_snapshot "6-test-shoot"
  exit 1
fi

# Re-verify candidate component images after Shoot suites to catch any mid-run operator/GRM drift.
verify_candidate_images "post-test"

# Record which CSI image digests ran in the Shoot that just passed, so that a release
# pins exactly these images in the extension's imagevector/images.yaml (Stage 8).
echo "--- Recording the digests of the tested CSI images ---"
rm -f "${CSI_IMAGE_DIGESTS_FILE}"
if ! go test -v -timeout=15m "${REPO_ROOT}/integration/release/csiimages" \
  -args \
  --release-configuration-file-path="${UPDATED_PIPELINE_CONFIG_FILE}" \
  --gardener-artifacts-version="${GARDENER_ARTIFACTS_VERSION}" \
  --csi-image-digests-file="${CSI_IMAGE_DIGESTS_FILE}"; then
  rm -f "${CSI_IMAGE_DIGESTS_FILE}"
  if [[ "${RELEASE_MODE}" == "release" && "${EXT_NEEDS_RELEASE}" == "true" ]]; then
    echo "::error::Could not record the digests of the tested CSI images; the extension release cannot pin them."
    capture_snapshot "6-test-shoot"
    exit 1
  fi
  echo "::warning::Could not record the digests of the tested CSI images; an extension release would fail here."
fi

echo "All Shoot functional and conformance test suites passed!"
