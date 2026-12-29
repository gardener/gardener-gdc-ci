#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 Google LLC
#
# SPDX-License-Identifier: Apache-2.0

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/release/helpers/constants.sh
source "${SCRIPT_DIR}/helpers/constants.sh"
# shellcheck source=scripts/ci-common.sh
source "${REPO_ROOT}/scripts/ci-common.sh"
# shellcheck source=scripts/release/helpers/imagevector.sh
source "${SCRIPT_DIR}/helpers/imagevector.sh"
# shellcheck source=scripts/release/helpers/github_release.sh
source "${SCRIPT_DIR}/helpers/github_release.sh"

echo "=== Stage 8: Promote Certified Artifacts from GHCR to Gardener Registry ==="

if [[ ! -f "${RELEASE_METADATA_FILE}" ]]; then
  echo "::error::Release metadata file (${RELEASE_METADATA_FILE}) not found." >&2
  exit 1
fi

RELEASE_MODE="${RELEASE_MODE:-$(yq -r '.releaseMode // "snapshot"' "${RELEASE_METADATA_FILE}")}"
NEXT_VERSION="${NEXT_VERSION:-$(yq -r '.nextVersion // "bump-patch"' "${RELEASE_METADATA_FILE}")}"
GARDENER_ARTIFACTS_VERSION="$(yq -r '.gardenerArtifactsVersion' "${RELEASE_METADATA_FILE}")"
EXTENSION_GDC_ARTIFACTS_VERSION="$(yq -r '.extensionGDCArtifactsVersion // .gardenerArtifactsVersion' "${RELEASE_METADATA_FILE}")"
MCM_PROVIDER_GDC_ARTIFACTS_VERSION="$(yq -r '.mcmProviderGDCArtifactsVersion // .gardenerArtifactsVersion' "${RELEASE_METADATA_FILE}")"
EXTERNAL_DNS_ARTIFACTS_VERSION="$(yq -r '.externalDNSArtifactsVersion' "${RELEASE_METADATA_FILE}")"
CLOUD_PROVIDER_GDC_ARTIFACTS_VERSION="$(yq -r '.cloudProviderGDCArtifactsVersion // .gardenerArtifactsVersion' "${RELEASE_METADATA_FILE}")"

EXT_NEEDS_RELEASE="$(yq -r '.components.gardenerExtensionProviderGDC.needsRelease != false' "${RELEASE_METADATA_FILE}")"
MCM_NEEDS_RELEASE="$(yq -r '.components.machineControllerManagerProviderGDC.needsRelease != false' "${RELEASE_METADATA_FILE}")"
CCM_NEEDS_RELEASE="$(yq -r '.components.cloudProviderGDC.needsRelease != false' "${RELEASE_METADATA_FILE}")"

EXT_LAST_TAG="$(yq -r '.components.gardenerExtensionProviderGDC.lastReleaseTag // ""' "${RELEASE_METADATA_FILE}")"
MCM_LAST_TAG="$(yq -r '.components.machineControllerManagerProviderGDC.lastReleaseTag // ""' "${RELEASE_METADATA_FILE}")"
CCM_LAST_TAG="$(yq -r '.components.cloudProviderGDC.lastReleaseTag // ""' "${RELEASE_METADATA_FILE}")"
EXT_COMMIT_SHA="$(yq -r '.components.gardenerExtensionProviderGDC.commitSHA // ""' "${RELEASE_METADATA_FILE}")"
EXT_REPO="$(yq -r '.components.gardenerExtensionProviderGDC.repository' "${RELEASE_METADATA_FILE}")"
EXT_REF="$(yq -r '.components.gardenerExtensionProviderGDC.ref' "${RELEASE_METADATA_FILE}")"
MCM_COMMIT_SHA="$(yq -r '.components.machineControllerManagerProviderGDC.commitSHA // ""' "${RELEASE_METADATA_FILE}")"
MCM_REPO="$(yq -r '.components.machineControllerManagerProviderGDC.repository' "${RELEASE_METADATA_FILE}")"
MCM_REF="$(yq -r '.components.machineControllerManagerProviderGDC.ref' "${RELEASE_METADATA_FILE}")"
DNS_COMMIT_SHA="$(yq -r '.components.externalDNSManagement.commitSHA // ""' "${RELEASE_METADATA_FILE}")"
DNS_REPO="$(yq -r '.components.externalDNSManagement.repository' "${RELEASE_METADATA_FILE}")"
DNS_REF="$(yq -r '.components.externalDNSManagement.ref' "${RELEASE_METADATA_FILE}")"
CCM_COMMIT_SHA="$(yq -r '.components.cloudProviderGDC.commitSHA // ""' "${RELEASE_METADATA_FILE}")"
CCM_REPO="$(yq -r '.components.cloudProviderGDC.repository' "${RELEASE_METADATA_FILE}")"
CCM_REF="$(yq -r '.components.cloudProviderGDC.ref' "${RELEASE_METADATA_FILE}")"
EXT_CHART_VERSION="${EXTENSION_GDC_ARTIFACTS_VERSION#v}"

# A release pins the CSI images of the extension to the digests that ran in the tested
# Shoot. Check that this is possible before any image, tag or release is published.
if [[ "${RELEASE_MODE}" == "release" && "${EXT_NEEDS_RELEASE}" == "true" ]]; then
  TESTED_EXT_IMAGEVECTOR="${RELEASE_WORK_DIR}/src/gardener-extension-provider-gdc/imagevector/images.yaml"
  if ! resolve_csi_imagevector_tags "${TESTED_EXT_IMAGEVECTOR}" "${CSI_IMAGE_DIGESTS_FILE}" >/dev/null; then
    echo "::error::Cannot pin the CSI images of gardener-extension-provider-gdc to the digests of the tested Shoot; nothing was published." >&2
    exit 1
  fi
fi

# Optional OCM release-notes attachment must belong to this run; preserve Stage 1b SAST SARIFs if present.
rm -f "${RELEASE_WORK_DIR}/gdc-release-notes.md"
if [[ "${RELEASE_MODE}" == "release" ]]; then
  rm -f "${RELEASE_ARTIFACTS_DIR}/gosec-report.sarif"
fi

IMAGES=()

# In `snapshot` mode, promote the candidate extension images directly from GHCR.
# In `release` mode, extension images are compiled and pushed after reapplying the
# updated `imagevector/images.yaml` onto the exact tested commit SHA (`EXT_COMMIT_SHA`).
if [[ "${RELEASE_MODE}" == "snapshot" ]]; then
  IMAGES+=(
    "gardener-extension-provider-gdch:${EXTENSION_GDC_ARTIFACTS_VERSION}"
    "gardener-extension-admission-gdch:${EXTENSION_GDC_ARTIFACTS_VERSION}"
  )
elif [[ "${EXT_NEEDS_RELEASE}" != "true" ]]; then
  echo "Skipping Gardener release registry promotion for gardener-extension-provider-gdc: no code changes since ${EXT_LAST_TAG}."
fi

if [[ "${RELEASE_MODE}" == "snapshot" || "${MCM_NEEDS_RELEASE}" == "true" ]]; then
  IMAGES+=(
    "machine-controller-manager-provider-gdch:${MCM_PROVIDER_GDC_ARTIFACTS_VERSION}"
  )
else
  echo "Skipping Gardener release registry promotion for machine-controller-manager-provider-gdc: no code changes since ${MCM_LAST_TAG}."
fi

if [[ "${RELEASE_MODE}" == "snapshot" || "${CCM_NEEDS_RELEASE}" == "true" ]]; then
  IMAGES+=(
    "cloud-controller-manager-gdch:${CLOUD_PROVIDER_GDC_ARTIFACTS_VERSION}"
  )
else
  echo "Skipping Gardener release registry promotion for cloud-provider-gdc: no code changes since ${CCM_LAST_TAG}."
fi

# Publish tested `external-dnsman2-gdch` image to `${PUBLIC_REGISTRY}` (`snapshots` or `releases/gardener/gardener-gdc-ci`)
# so consumers have the exact certified version alongside the GDC release artifacts.
IMAGES+=(
  "external-dnsman2-gdch:${EXTERNAL_DNS_ARTIFACTS_VERSION}"
)

PUBLISHED_IMAGES_JSON="[]"

for item in "${IMAGES[@]}"; do
  name="${item%%:*}"
  version_tag="${item##*:}"
  src_image="${GHCR_REGISTRY}/${name}:${version_tag}"
  dst_image="${PUBLIC_REGISTRY}/${name}:${version_tag}"

  echo "Promoting ${src_image} -> ${dst_image}..."
  retry_with_backoff docker pull "${src_image}"
  docker tag "${src_image}" "${dst_image}"
  retry_with_backoff docker push "${dst_image}"

  PUBLISHED_IMAGES_JSON="$(jq --arg name "${name}" --arg image "${dst_image}" --arg version "${version_tag}" \
    '. + [{"component": $name, "image": $image, "version": $version}]' <<< "${PUBLISHED_IMAGES_JSON}")"
done

# Step 5: Since Helm charts are not compile-time embedded, continue sourcing them from GHCR / Stage 1
# candidate artifacts (`${CHARTS_OUT_DIR}`) to publish to the Gardener Release Registry.
CHARTS_OUT_DIR="${RELEASE_ARTIFACTS_DIR}/charts"
PUBLISHED_CHARTS_JSON="[]"
if [[ "${RELEASE_MODE}" == "snapshot" || "${EXT_NEEDS_RELEASE}" == "true" ]]; then
  if [[ -d "${CHARTS_OUT_DIR}" ]]; then
    for chart_tgz in "${CHARTS_OUT_DIR}"/*.tgz; do
      [[ -e "${chart_tgz}" ]] || continue
      chart_file="$(basename "${chart_tgz}")"
      echo "Promoting Helm chart ${chart_file} -> oci://${PUBLIC_REGISTRY}/charts..."
      if [[ -f "${HOME}/.docker/config.json" ]]; then
        retry_with_backoff helm push --registry-config "${HOME}/.docker/config.json" "${chart_tgz}" "oci://${PUBLIC_REGISTRY}/charts"
      else
        retry_with_backoff helm push "${chart_tgz}" "oci://${PUBLIC_REGISTRY}/charts"
      fi
      PUBLISHED_CHARTS_JSON="$(jq --arg chart "oci://${PUBLIC_REGISTRY}/charts/${chart_file%.tgz}" \
        '. + [$chart]' <<< "${PUBLISHED_CHARTS_JSON}")"
    done
  fi
else
  echo "Skipping Gardener release registry Helm chart promotion: no code changes in gardener-extension-provider-gdc since ${EXT_LAST_TAG}."
fi

compute_next_dev_version() {
  local ver="${1#v}"
  local op="$2"
  local major minor patch
  IFS='.' read -r major minor patch <<< "${ver%%-*}"
  case "${op}" in
    bump-patch)
      echo "v${major}.${minor}.$((patch + 1))-dev"
      ;;
    bump-minor)
      echo "v${major}.$((minor + 1)).0-dev"
      ;;
    bump-major)
      echo "v$((major + 1)).0.0-dev"
      ;;
    noop)
      echo ""
      ;;
    *)
      echo "::error::Unsupported next_version operation: ${op}" >&2
      return 1
      ;;
  esac
}

generate_subcomponent_notes_for_range() {
  local repo_url="$1"
  local from_tag="$2"
  local to_ver="$3"
  local subcomponent_notes_out="$4"

  local repo_slug="${repo_url#https://github.com/}"
  repo_slug="${repo_slug%.git}"
  local push_token="${GDC_RELEASE_GITHUB_TOKEN:-${GH_TOKEN:-}}"
  local tmp_dir
  tmp_dir="$(mktemp -d)"

  if git clone --tags "${repo_url}" "${tmp_dir}" >/dev/null 2>&1; then
    if git -C "${tmp_dir}" rev-parse -q --verify "refs/tags/${to_ver}" >/dev/null 2>&1; then
      git -C "${tmp_dir}" checkout "refs/tags/${to_ver}" >/dev/null 2>&1 || true
    fi
    GDC_RELEASE_GITHUB_TOKEN="${push_token}" python3 "${SCRIPT_DIR}/helpers/generate_release_notes.py" \
      --repo-dir "${tmp_dir}" \
      --repo-slug "${repo_slug}" \
      --version "${to_ver}" \
      --from-tag "${from_tag}" \
      --output "${tmp_dir}/full-notes.md" \
      --subcomponent-output "${subcomponent_notes_out}" || true
  fi
  rm -rf "${tmp_dir}"
}

tag_and_bump_gdc_repository() {
  local repo_url="$1"
  local ref="$2"
  local certified_sha="$3"
  local release_ver="$4"
  local next_op="$5"
  local last_tag="$6"
  local subcomponent_notes_out="$7"
  local persist_notes_out="$8"
  shift 8
  local extra_notes_args=("$@")

  local repo_slug="${repo_url#https://github.com/}"
  repo_slug="${repo_slug%.git}"

  local push_token="${GDC_RELEASE_GITHUB_TOKEN:-${GH_TOKEN:-}}"
  if [[ -z "${push_token}" ]]; then
    echo "::error::GDC_RELEASE_GITHUB_TOKEN (or GH_TOKEN) is required to tag and bump ${repo_slug} in release mode." >&2
    return 1
  fi

  local auth_url="https://x-access-token:${push_token}@github.com/${repo_slug}.git"
  local work_dir bump_stage_dir
  work_dir="$(mktemp -d)"
  bump_stage_dir="$(mktemp -d)"
  # shellcheck disable=SC2064
  trap "rm -rf '${work_dir}' '${bump_stage_dir}'; trap - RETURN" RETURN

  echo "Tagging ${repo_slug} with release ${release_ver} (last_tag=${last_tag:-none}, next_version=${next_op})..."
  git clone "${auth_url}" "${work_dir}" >/dev/null 2>&1

  local target_branch="main"
  if git -C "${work_dir}" ls-remote --exit-code --heads origin "${ref}" >/dev/null 2>&1; then
    target_branch="${ref}"
  fi
  git -C "${work_dir}" checkout "${target_branch}" >/dev/null 2>&1

  local tag_commit_sha
  if [[ -n "${certified_sha}" ]]; then
    tag_commit_sha="$(git -C "${work_dir}" rev-parse --verify "${certified_sha}^{commit}")"
    git -C "${work_dir}" checkout --detach "${tag_commit_sha}" >/dev/null 2>&1
  else
    tag_commit_sha="$(git -C "${work_dir}" rev-parse --verify "HEAD^{commit}")"
  fi

  local effective_from_tag="${last_tag}"
  if [[ "${effective_from_tag}" == "${release_ver}" ]]; then
    effective_from_tag="$(git -C "${work_dir}" tag --list 'v*' --sort=-v:refname | grep -vxF "${release_ver}" | head -n 1 || true)"
  fi

  # Stage post-release bump files relative to origin/${target_branch} without mutating
  # the checked-out certified tree (so tag diff checks and release notes stay exact).
  local bump_files=()
  local next_dev_ver=""
  if [[ "${next_op}" != "noop" ]]; then
    next_dev_ver="$(compute_next_dev_version "${release_ver}" "${next_op}")"
    if [[ -n "${next_dev_ver}" ]]; then
      local current_branch_version=""
      current_branch_version="$(git -C "${work_dir}" show "origin/${target_branch}:VERSION" 2>/dev/null | tr -d '[:space:]' || true)"
      if [[ "${current_branch_version}" != "${next_dev_ver}" ]]; then
        echo "${next_dev_ver}" > "${bump_stage_dir}/VERSION"
        bump_files+=("VERSION")
      fi
    fi
  fi

  # If releasing gardener-extension-provider-gdc, record certified MCM/CCM image updates
  # in release notes and stage the digest-pinned imagevector/images.yaml for the post-release PR
  # (the published extension Docker images already have this update baked in).
  if [[ -f "${work_dir}/imagevector/images.yaml" ]]; then
    local prev_mcm_tag prev_ccm_tag prev_imagevector_file="${work_dir}/imagevector/images.yaml"
    if [[ -n "${effective_from_tag}" ]] && git -C "${work_dir}" show "${effective_from_tag}:imagevector/images.yaml" > "${work_dir}/prev-images.yaml" 2>/dev/null; then
      prev_imagevector_file="${work_dir}/prev-images.yaml"
    fi
    prev_mcm_tag="$(read_imagevector_version "${prev_imagevector_file}" "machine-controller-manager-provider-gdch")"
    prev_ccm_tag="$(read_imagevector_version "${prev_imagevector_file}" "cloud-controller-manager")"
    rm -f "${work_dir}/prev-images.yaml"

    if git -C "${work_dir}" cat-file -e "origin/${target_branch}:imagevector/images.yaml" 2>/dev/null; then
      local mcm_digest="${MCM_IMAGE_DIGEST:-}"
      local ccm_digest="${CCM_IMAGE_DIGEST:-}"
      if [[ -z "${mcm_digest}" ]]; then
        mcm_digest="$(retry_with_backoff resolve_image_digest "${PUBLIC_REGISTRY}/machine-controller-manager-provider-gdch:${MCM_PROVIDER_GDC_ARTIFACTS_VERSION}")"
      fi
      if [[ -z "${ccm_digest}" ]]; then
        ccm_digest="$(retry_with_backoff resolve_image_digest "${PUBLIC_REGISTRY}/cloud-controller-manager-gdch:${CLOUD_PROVIDER_GDC_ARTIFACTS_VERSION}")"
      fi
      mkdir -p "${bump_stage_dir}/imagevector"
      git -C "${work_dir}" show "origin/${target_branch}:imagevector/images.yaml" > "${bump_stage_dir}/imagevector/images.yaml.orig"
      cp "${bump_stage_dir}/imagevector/images.yaml.orig" "${bump_stage_dir}/imagevector/images.yaml"
      update_extension_imagevector "${bump_stage_dir}/imagevector/images.yaml" \
        "${MCM_PROVIDER_GDC_ARTIFACTS_VERSION}" \
        "${CLOUD_PROVIDER_GDC_ARTIFACTS_VERSION}" \
        "${PUBLIC_REGISTRY}" \
        "${mcm_digest}" \
        "${ccm_digest}"
      update_extension_imagevector_csi "${bump_stage_dir}/imagevector/images.yaml" "${CSI_IMAGE_DIGESTS_FILE:-}"
      validate_imagevector_for_release "${bump_stage_dir}/imagevector/images.yaml"
      if ! cmp -s "${bump_stage_dir}/imagevector/images.yaml.orig" "${bump_stage_dir}/imagevector/images.yaml"; then
        bump_files+=("imagevector/images.yaml")
      fi
      rm -f "${bump_stage_dir}/imagevector/images.yaml.orig"
    fi
    extra_notes_args+=(
      "--image-update" "machine-controller-manager-provider-gdch:${prev_mcm_tag}:${MCM_PROVIDER_GDC_ARTIFACTS_VERSION}"
      "--image-update" "cloud-controller-manager:${prev_ccm_tag}:${CLOUD_PROVIDER_GDC_ARTIFACTS_VERSION}"
    )

    # If a subcomponent was already tagged in a previous partial attempt (so MCM_NEEDS_RELEASE or
    # CCM_NEEDS_RELEASE was false on retry, but imagevector/images.yaml is still advancing from
    # prev_tag to the new version), generate its subcomponent notes on demand for idempotency.
    if [[ -n "${MCM_SUBCOMPONENT_NOTES:-}" && ! -f "${MCM_SUBCOMPONENT_NOTES}" && -n "${prev_mcm_tag}" && "${prev_mcm_tag}" != "${MCM_PROVIDER_GDC_ARTIFACTS_VERSION}" ]]; then
      generate_subcomponent_notes_for_range "${MCM_REPO}" "${prev_mcm_tag}" "${MCM_PROVIDER_GDC_ARTIFACTS_VERSION}" "${MCM_SUBCOMPONENT_NOTES}"
      if [[ -f "${MCM_SUBCOMPONENT_NOTES}" ]]; then
        extra_notes_args+=("--subcomponent-notes" "${MCM_SUBCOMPONENT_NOTES}")
      fi
    fi
    if [[ -n "${CCM_SUBCOMPONENT_NOTES:-}" && ! -f "${CCM_SUBCOMPONENT_NOTES}" && -n "${prev_ccm_tag}" && "${prev_ccm_tag}" != "${CLOUD_PROVIDER_GDC_ARTIFACTS_VERSION}" ]]; then
      generate_subcomponent_notes_for_range "${CCM_REPO}" "${prev_ccm_tag}" "${CLOUD_PROVIDER_GDC_ARTIFACTS_VERSION}" "${CCM_SUBCOMPONENT_NOTES}"
      if [[ -f "${CCM_SUBCOMPONENT_NOTES}" ]]; then
        extra_notes_args+=("--subcomponent-notes" "${CCM_SUBCOMPONENT_NOTES}")
      fi
    fi
  fi

  # Generate SAP Gardener-formatted release notes from the exact certified commit
  local notes_file="${bump_stage_dir}/.release-notes.md"
  local sub_args=()
  if [[ -n "${subcomponent_notes_out}" ]]; then
    sub_args=("--subcomponent-output" "${subcomponent_notes_out}")
  fi
  GDC_RELEASE_GITHUB_TOKEN="${push_token}" python3 "${SCRIPT_DIR}/helpers/generate_release_notes.py" \
    --repo-dir "${work_dir}" \
    --repo-slug "${repo_slug}" \
    --version "${release_ver}" \
    --from-tag "${effective_from_tag}" \
    --output "${notes_file}" \
    "${sub_args[@]}" \
    "${extra_notes_args[@]}"

  # Persist the aggregated release notes outside the temp dir so later pipeline stages
  # (e.g. embedding them into the OCM component descriptor) can consume them.
  if [[ -n "${persist_notes_out}" ]]; then
    cp "${notes_file}" "${persist_notes_out}"
  fi

  # 1. Tag the already-merged certified commit directly (no direct push to protected branch,
  #    no force-push on immutable release tags).
  ensure_release_tag "${work_dir}" "${repo_slug}" "${release_ver}" "${tag_commit_sha}" "${push_token}"

  # 2. Create or update GitHub Release referencing the verified tag.
  #    Set CREATE_GITHUB_RELEASE_AS_DRAFT=true for releases that need Stage 9 assets
  #    (such as component-descriptor.yaml) attached before publishing and locking under
  #    GitHub Immutable Releases.
  create_or_update_github_release \
    "${repo_slug}" \
    "${release_ver}" \
    "${notes_file}" \
    "${push_token}" \
    "${CREATE_GITHUB_RELEASE_AS_DRAFT:-false}"

  # 3. Open (or update) a post-release bump PR via GraphQL createCommitOnBranch so branch
  #    protection rulesets (pull_request, update, required_signatures) are respected.
  open_or_update_post_release_bump_pr \
    "${repo_slug}" \
    "${target_branch}" \
    "${release_ver}" \
    "${next_dev_ver}" \
    "${push_token}" \
    "${bump_stage_dir}" \
    ${bump_files[@]+"${bump_files[@]}"}
}

# Run gosec SAST on the extension source tree (already cloned at the certified commit)
# and persist the SARIF report so it can be attached to the OCM component descriptor.
# Blocking: unsuppressed SAST findings or scan failures abort the release.
# Use a pinned gosec version supporting Go 1.26 with Gardener's canonical sast.sh.
run_gosec_sast_scan() {
  local src_dir="$1"
  local report_out="$2"
  local gosec_version="v2.30.0"
  local gosec_bin_dir="${RELEASE_WORK_DIR}/sast-bin"

  # Resolve dependencies before locating the module's scan script or running gosec.
  if ! ( cd "${src_dir}" && go mod download ); then
    echo "::error::Could not resolve scan dependencies for gosec SAST scan." >&2
    return 1
  fi
  local gardener_hack_dir
  if ! gardener_hack_dir="$(cd "${src_dir}" && go list -m -f '{{.Dir}}' github.com/gardener/gardener)"; then
    echo "::error::Could not locate Gardener module for gosec SAST scan." >&2
    return 1
  fi
  gardener_hack_dir="${gardener_hack_dir}/hack"
  if [[ ! -f "${gardener_hack_dir}/sast.sh" ]]; then
    echo "::error::Gardener sast.sh not found at ${gardener_hack_dir}." >&2
    return 1
  fi

  echo "Installing gosec (${gosec_version}) for SAST scan of gardener-extension-provider-gdc..."
  if ! GOBIN="${gosec_bin_dir}" go install "github.com/securego/gosec/v2/cmd/gosec@${gosec_version}"; then
    echo "::error::Could not install gosec (${gosec_version}) for SAST scan." >&2
    return 1
  fi

  echo "Running gosec SAST scan on gardener-extension-provider-gdc source..."
  # sast.sh invokes `gosec` from PATH and exits non-zero when unsuppressed findings are detected.
  if ! ( cd "${src_dir}" && PATH="${gosec_bin_dir}:${PATH}" bash "${gardener_hack_dir}/sast.sh" \
      --gosec-report true --report-dir "$(dirname "${report_out}")" --report-fname "$(basename "${report_out}")" ); then
    echo "::error::gosec SAST scan failed or reported unsuppressed security findings in gardener-extension-provider-gdc." >&2
    return 1
  fi

  if [[ ! -s "${report_out}" ]]; then
    echo "::error::gosec did not produce a SARIF report at ${report_out}." >&2
    return 1
  fi

  local unsuppressed_count
  unsuppressed_count="$(jq '[.runs[0].results[]? | select((.suppressions // []) | length == 0)] | length' "${report_out}")"
  if [[ "${unsuppressed_count}" -gt 0 ]]; then
    echo "::error::gosec SAST scan reported ${unsuppressed_count} unsuppressed finding(s) in ${report_out}." >&2
    return 1
  fi

  echo "gosec SAST scan passed with 0 unsuppressed findings. Report written to ${report_out}."
}

build_and_publish_extension_release_images() {
  local repo_url="$1"
  local exact_sha="$2"
  local release_ver="$3"
  local mcm_digest="${4:-${MCM_IMAGE_DIGEST:-}}"
  local ccm_digest="${5:-${CCM_IMAGE_DIGEST:-}}"

  local ext_build_dir
  ext_build_dir="$(mktemp -d)"

  echo "Cloning ${repo_url} at exact certified commit ${exact_sha} to build release images with updated imagevector..."
  git clone "${repo_url}" "${ext_build_dir}" >/dev/null 2>&1
  git -C "${ext_build_dir}" checkout "${exact_sha}" >/dev/null 2>&1

  if [[ -z "${mcm_digest}" ]]; then
    mcm_digest="$(retry_with_backoff resolve_image_digest "${PUBLIC_REGISTRY}/machine-controller-manager-provider-gdch:${MCM_PROVIDER_GDC_ARTIFACTS_VERSION}")"
  fi
  if [[ -z "${ccm_digest}" ]]; then
    ccm_digest="$(retry_with_backoff resolve_image_digest "${PUBLIC_REGISTRY}/cloud-controller-manager-gdch:${CLOUD_PROVIDER_GDC_ARTIFACTS_VERSION}")"
  fi

  echo "Applying imagevector/images.yaml updates (MCM=${MCM_PROVIDER_GDC_ARTIFACTS_VERSION}@${mcm_digest}, CCM=${CLOUD_PROVIDER_GDC_ARTIFACTS_VERSION}@${ccm_digest}) on commit ${exact_sha}..."
  update_extension_imagevector "${ext_build_dir}/imagevector/images.yaml" \
    "${MCM_PROVIDER_GDC_ARTIFACTS_VERSION}" \
    "${CLOUD_PROVIDER_GDC_ARTIFACTS_VERSION}" \
    "${PUBLIC_REGISTRY}" \
    "${mcm_digest}" \
    "${ccm_digest}"
  update_extension_imagevector_csi "${ext_build_dir}/imagevector/images.yaml" "${CSI_IMAGE_DIGESTS_FILE:-}"
  validate_imagevector_for_release "${ext_build_dir}/imagevector/images.yaml"
  echo "${release_ver}" > "${ext_build_dir}/VERSION"

  # Scan the release source before building or publishing its images.
  run_gosec_sast_scan "${ext_build_dir}" "${RELEASE_ARTIFACTS_DIR}/gosec-report.sarif"

  echo "Compiling and building gardener-extension-provider-gdc Docker images (${release_ver})..."
  REGISTRY="${PUBLIC_REGISTRY}" IMAGE_TAG="${release_ver}" make -C "${ext_build_dir}" docker-images

  for ext_img in "gardener-extension-provider-gdch" "gardener-extension-admission-gdch"; do
    local dst_image="${PUBLIC_REGISTRY}/${ext_img}:${release_ver}"
    echo "Pushing compiled release image ${dst_image} to Gardener Release Registry..."
    retry_with_backoff docker push "${dst_image}"
    PUBLISHED_IMAGES_JSON="$(jq --arg name "${ext_img}" --arg image "${dst_image}" --arg version "${release_ver}" \
      '. + [{"component": $name, "image": $image, "version": $version}]' <<< "${PUBLISHED_IMAGES_JSON}")"
  done

  rm -rf "${ext_build_dir}"
}

if [[ "${RELEASE_MODE}" == "release" ]]; then
  echo "=== Building Release Extension Images, Updating imagevector/images.yaml, Tagging & Bumping VERSION in Changed GDC Repositories ==="
  MCM_SUBCOMPONENT_NOTES="${RELEASE_WORK_DIR}/mcm-subcomponent-notes.md"
  CCM_SUBCOMPONENT_NOTES="${RELEASE_WORK_DIR}/ccm-subcomponent-notes.md"
  EXT_RELEASE_NOTES="${RELEASE_WORK_DIR}/gdc-release-notes.md"
  rm -f "${MCM_SUBCOMPONENT_NOTES}" "${CCM_SUBCOMPONENT_NOTES}"

  # 1. Release machine-controller-manager-provider-gdc first (if changed)
  if [[ "${MCM_NEEDS_RELEASE}" == "true" ]]; then
    tag_and_bump_gdc_repository \
      "${MCM_REPO}" \
      "${MCM_REF}" \
      "${MCM_COMMIT_SHA}" \
      "${MCM_PROVIDER_GDC_ARTIFACTS_VERSION}" \
      "${NEXT_VERSION}" \
      "${MCM_LAST_TAG}" \
      "${MCM_SUBCOMPONENT_NOTES}" \
      "" \
      --oci-image "machine-controller-manager-provider-gdch=${PUBLIC_REGISTRY}/machine-controller-manager-provider-gdch:${MCM_PROVIDER_GDC_ARTIFACTS_VERSION}"
  else
    echo "Skipping Git tag and VERSION bump for ${MCM_REPO}: no code changes since ${MCM_LAST_TAG}."
  fi

  # 2. Release cloud-provider-gdc second (if changed)
  if [[ "${CCM_NEEDS_RELEASE}" == "true" ]]; then
    tag_and_bump_gdc_repository \
      "${CCM_REPO}" \
      "${CCM_REF}" \
      "${CCM_COMMIT_SHA}" \
      "${CLOUD_PROVIDER_GDC_ARTIFACTS_VERSION}" \
      "${NEXT_VERSION}" \
      "${CCM_LAST_TAG}" \
      "${CCM_SUBCOMPONENT_NOTES}" \
      "" \
      --oci-image "cloud-controller-manager-gdch=${PUBLIC_REGISTRY}/cloud-controller-manager-gdch:${CLOUD_PROVIDER_GDC_ARTIFACTS_VERSION}"
  else
    echo "Skipping Git tag and VERSION bump for ${CCM_REPO}: no code changes since ${CCM_LAST_TAG}."
  fi

  # 3. Release gardener-extension-provider-gdc last (if changed directly or transitively via MCM/CCM)
  if [[ "${EXT_NEEDS_RELEASE}" == "true" ]]; then
    # Resolve the immutable OCI manifest/index digests of the release-registry MCM and CCM
    # images once so the compiled extension binary and the post-release bump PR record the
    # exact same `<tag>@sha256:<digest>` values (whether newly promoted or reused).
    echo "Resolving immutable SHA256 digests for certified subcomponent images in ${PUBLIC_REGISTRY}..."
    MCM_IMAGE_DIGEST="$(retry_with_backoff resolve_image_digest "${PUBLIC_REGISTRY}/machine-controller-manager-provider-gdch:${MCM_PROVIDER_GDC_ARTIFACTS_VERSION}")"
    CCM_IMAGE_DIGEST="$(retry_with_backoff resolve_image_digest "${PUBLIC_REGISTRY}/cloud-controller-manager-gdch:${CLOUD_PROVIDER_GDC_ARTIFACTS_VERSION}")"
    echo "  machine-controller-manager-provider-gdch: ${MCM_PROVIDER_GDC_ARTIFACTS_VERSION}@${MCM_IMAGE_DIGEST}"
    echo "  cloud-controller-manager-gdch:            ${CLOUD_PROVIDER_GDC_ARTIFACTS_VERSION}@${CCM_IMAGE_DIGEST}"

    # First: Clone extension-provider at exact tested commit SHA, apply imagevector/images.yaml,
    # compile & build Docker images, and push them directly to Gardener Release Registry
    build_and_publish_extension_release_images \
      "${EXT_REPO}" \
      "${EXT_COMMIT_SHA}" \
      "${EXTENSION_GDC_ARTIFACTS_VERSION}" \
      "${MCM_IMAGE_DIGEST}" \
      "${CCM_IMAGE_DIGEST}"

    EXT_NOTES_ARGS=(
      --helm-chart "admission-gdch-application-helm=${PUBLIC_REGISTRY}/charts/admission-gdch-application-helm:${EXT_CHART_VERSION}"
      --helm-chart "admission-gdch-runtime-helm=${PUBLIC_REGISTRY}/charts/admission-gdch-runtime-helm:${EXT_CHART_VERSION}"
      --helm-chart "gardener-extension-provider-gdch-helm=${PUBLIC_REGISTRY}/charts/gardener-extension-provider-gdch-helm:${EXT_CHART_VERSION}"
      --oci-image "gardener-extension-admission-gdch=${PUBLIC_REGISTRY}/gardener-extension-admission-gdch:${EXTENSION_GDC_ARTIFACTS_VERSION}"
      --oci-image "gardener-extension-provider-gdch=${PUBLIC_REGISTRY}/gardener-extension-provider-gdch:${EXTENSION_GDC_ARTIFACTS_VERSION}"
      --oci-image "machine-controller-manager-provider-gdch=${PUBLIC_REGISTRY}/machine-controller-manager-provider-gdch:${MCM_PROVIDER_GDC_ARTIFACTS_VERSION}"
      --oci-image "cloud-controller-manager-gdch=${PUBLIC_REGISTRY}/cloud-controller-manager-gdch:${CLOUD_PROVIDER_GDC_ARTIFACTS_VERSION}"
      --oci-image "external-dnsman2-gdch=${PUBLIC_REGISTRY}/external-dnsman2-gdch:${EXTERNAL_DNS_ARTIFACTS_VERSION}"
    )
    if [[ -f "${MCM_SUBCOMPONENT_NOTES}" ]]; then
      EXT_NOTES_ARGS+=(--subcomponent-notes "${MCM_SUBCOMPONENT_NOTES}")
    fi
    if [[ -f "${CCM_SUBCOMPONENT_NOTES}" ]]; then
      EXT_NOTES_ARGS+=(--subcomponent-notes "${CCM_SUBCOMPONENT_NOTES}")
    fi

    # Final step: Tag the exact certified commit, create a draft GitHub Release with
    # cascaded release notes (published in Stage 9 after attaching component-descriptor.yaml
    # so GitHub Immutable Releases locks the release with its asset), and open a
    # post-release PR updating VERSION and imagevector/images.yaml.
    CREATE_GITHUB_RELEASE_AS_DRAFT="true" tag_and_bump_gdc_repository \
      "${EXT_REPO}" \
      "${EXT_REF}" \
      "${EXT_COMMIT_SHA}" \
      "${EXTENSION_GDC_ARTIFACTS_VERSION}" \
      "${NEXT_VERSION}" \
      "${EXT_LAST_TAG}" \
      "" \
      "${EXT_RELEASE_NOTES}" \
      "${EXT_NOTES_ARGS[@]}"
  else
    echo "Skipping Git tag, image build, and VERSION bump for ${EXT_REPO}: no code changes since ${EXT_LAST_TAG}."
  fi

  echo "Skipping Git tag and VERSION update for ${EXTERNAL_DNS_REPO}: upstream repository is read-only."
fi

jq -n \
  --arg releaseMode "${RELEASE_MODE}" \
  --arg releaseVersion "${GARDENER_ARTIFACTS_VERSION}" \
  --arg certifiedAt "$(date -u +"%Y-%m-%dT%H:%M:%SZ")" \
  --arg workflowRunId "${GITHUB_RUN_ID:-local}" \
  --arg publicRegistry "${PUBLIC_REGISTRY}" \
  --arg extRepo "${EXT_REPO}" \
  --arg extRef "${EXT_REF}" \
  --arg extCommitSHA "${EXT_COMMIT_SHA}" \
  --arg extVersion "${EXTENSION_GDC_ARTIFACTS_VERSION}" \
  --arg mcmRepo "${MCM_REPO}" \
  --arg mcmRef "${MCM_REF}" \
  --arg mcmCommitSHA "${MCM_COMMIT_SHA}" \
  --arg mcmVersion "${MCM_PROVIDER_GDC_ARTIFACTS_VERSION}" \
  --arg dnsRepo "${DNS_REPO}" \
  --arg dnsRef "${DNS_REF}" \
  --arg dnsCommitSHA "${DNS_COMMIT_SHA}" \
  --arg dnsVersion "${EXTERNAL_DNS_ARTIFACTS_VERSION}" \
  --arg ccmRepo "${CCM_REPO}" \
  --arg ccmRef "${CCM_REF}" \
  --arg ccmCommitSHA "${CCM_COMMIT_SHA}" \
  --arg ccmVersion "${CLOUD_PROVIDER_GDC_ARTIFACTS_VERSION}" \
  --arg extImage "${PUBLIC_REGISTRY}/gardener-extension-provider-gdch:${EXTENSION_GDC_ARTIFACTS_VERSION}" \
  --arg admissionImage "${PUBLIC_REGISTRY}/gardener-extension-admission-gdch:${EXTENSION_GDC_ARTIFACTS_VERSION}" \
  --arg mcmImage "${PUBLIC_REGISTRY}/machine-controller-manager-provider-gdch:${MCM_PROVIDER_GDC_ARTIFACTS_VERSION}" \
  --arg ccmImage "${PUBLIC_REGISTRY}/cloud-controller-manager-gdch:${CLOUD_PROVIDER_GDC_ARTIFACTS_VERSION}" \
  --arg dnsImage "${PUBLIC_REGISTRY}/external-dnsman2-gdch:${EXTERNAL_DNS_ARTIFACTS_VERSION}" \
  --arg providerChart "oci://${PUBLIC_REGISTRY}/charts/gardener-extension-provider-gdch-helm:${EXT_CHART_VERSION}" \
  --arg admissionApplicationChart "oci://${PUBLIC_REGISTRY}/charts/admission-gdch-application-helm:${EXT_CHART_VERSION}" \
  --arg admissionRuntimeChart "oci://${PUBLIC_REGISTRY}/charts/admission-gdch-runtime-helm:${EXT_CHART_VERSION}" \
  --argjson images "${PUBLISHED_IMAGES_JSON}" \
  --argjson charts "${PUBLISHED_CHARTS_JSON}" \
  '{
    releaseMode: $releaseMode,
    releaseVersion: $releaseVersion,
    certifiedAt: $certifiedAt,
    workflowRunId: $workflowRunId,
    publicRegistry: $publicRegistry,
    promotedImages: $images,
    promotedCharts: $charts,
    sources: [
      {name: "gardener-extension-provider-gdc", repository: $extRepo, ref: $extRef, commitSHA: $extCommitSHA, version: $extVersion},
      {name: "machine-controller-manager-provider-gdc", repository: $mcmRepo, ref: $mcmRef, commitSHA: $mcmCommitSHA, version: $mcmVersion},
      {name: "external-dns-management", repository: $dnsRepo, ref: $dnsRef, commitSHA: $dnsCommitSHA, version: $dnsVersion},
      {name: "cloud-provider-gdc", repository: $ccmRepo, ref: $ccmRef, commitSHA: $ccmCommitSHA, version: $ccmVersion}
    ],
    images: [
      {component: "gardener-extension-provider-gdch", image: $extImage, version: $extVersion},
      {component: "gardener-extension-admission-gdch", image: $admissionImage, version: $extVersion},
      {component: "machine-controller-manager-provider-gdch", image: $mcmImage, version: $mcmVersion},
      {component: "cloud-controller-manager-gdch", image: $ccmImage, version: $ccmVersion},
      {component: "external-dnsman2-gdch", image: $dnsImage, version: $dnsVersion}
    ],
    charts: [$providerChart, $admissionApplicationChart, $admissionRuntimeChart]
  }' > "${CERTIFIED_RELEASE_MANIFEST}"

echo "Certified artifacts promoted to ${PUBLIC_REGISTRY}. Manifest written to ${CERTIFIED_RELEASE_MANIFEST}:"
cat "${CERTIFIED_RELEASE_MANIFEST}"
