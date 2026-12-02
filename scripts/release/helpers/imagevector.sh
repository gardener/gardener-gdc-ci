#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 Google LLC
#
# SPDX-License-Identifier: Apache-2.0

IMAGEVECTOR_SHA256_RE='^sha256:[0-9a-f]{64}$'
IMAGEVECTOR_PINNED_TAG_RE='^v?[0-9]+\.[0-9]+\.[0-9]+(-[0-9A-Za-z.-]+)?@sha256:[0-9a-f]{64}$'

# Strips an optional `@sha256:...` digest suffix (or standalone `sha256:...` digest)
# from an imagevector `.tag` value, returning the bare tag string.
strip_imagevector_digest() {
  local raw="${1:-}"
  if [[ "${raw}" == sha256:* ]]; then
    echo ""
    return 0
  fi
  echo "${raw%%@sha256:*}"
}

# Extracts a validated `sha256:<64-hex>` digest from an imagevector `.tag` value
# (supporting `<tag>@sha256:<64-hex>` and standalone `sha256:<64-hex>`), or prints
# an empty string when no valid SHA256 digest is present.
extract_imagevector_digest() {
  local raw="${1:-}"
  local candidate=""
  if [[ "${raw}" == *@* ]]; then
    candidate="${raw#*@}"
  elif [[ "${raw}" == sha256:* ]]; then
    candidate="${raw}"
  fi
  if [[ "${candidate}" =~ ${IMAGEVECTOR_SHA256_RE} ]]; then
    echo "${candidate}"
  else
    echo ""
  fi
}

# Resolves the immutable multi-arch OCI manifest/index SHA256 digest (`sha256:<64-hex>`)
# for a published container image reference (`<repository>:<tag>`).
# Uses `docker buildx imagetools inspect` first, falling back to `crane digest` and
# `skopeo inspect --raw` (always enforcing TLS verification). Fails closed if
# resolution fails or the digest does not match `^sha256:[0-9a-f]{64}$`.
resolve_image_digest() {
  local image_ref="${1:-}"
  if [[ -z "${image_ref}" ]]; then
    echo "::error::resolve_image_digest requires a non-empty image reference" >&2
    return 1
  fi

  local digest=""
  local last_err=""
  local err_file
  err_file="$(mktemp)"

  if command -v docker >/dev/null 2>&1; then
    local raw_out=""
    if raw_out="$(docker buildx imagetools inspect --format '{{.Manifest.Digest}}' "${image_ref}" 2>"${err_file}")"; then
      digest="$(printf '%s' "${raw_out}" | tr -d '[:space:]')"
      if [[ "${digest}" =~ ${IMAGEVECTOR_SHA256_RE} ]]; then
        rm -f "${err_file}"
        echo "${digest}"
        return 0
      fi
      last_err="docker buildx imagetools inspect returned invalid digest '${digest}'"
    else
      last_err="$(cat "${err_file}" 2>/dev/null || true)"
    fi
  fi

  if command -v crane >/dev/null 2>&1; then
    local raw_out=""
    if raw_out="$(crane digest "${image_ref}" 2>"${err_file}")"; then
      digest="$(printf '%s' "${raw_out}" | tr -d '[:space:]')"
      if [[ "${digest}" =~ ${IMAGEVECTOR_SHA256_RE} ]]; then
        rm -f "${err_file}"
        echo "${digest}"
        return 0
      fi
      last_err="crane digest returned invalid digest '${digest}'"
    else
      last_err="$(cat "${err_file}" 2>/dev/null || true)"
    fi
  fi

  if command -v skopeo >/dev/null 2>&1; then
    local raw_manifest_file
    raw_manifest_file="$(mktemp)"
    digest=""
    if skopeo inspect --raw "docker://${image_ref}" >"${raw_manifest_file}" 2>"${err_file}" && [[ -s "${raw_manifest_file}" ]]; then
      if command -v sha256sum >/dev/null 2>&1; then
        digest="sha256:$(sha256sum "${raw_manifest_file}" | awk '{print $1}')"
      elif command -v shasum >/dev/null 2>&1; then
        digest="sha256:$(shasum -a 256 "${raw_manifest_file}" | awk '{print $1}')"
      fi
    else
      last_err="$(cat "${err_file}" 2>/dev/null || true)"
    fi
    rm -f "${raw_manifest_file}"
    if [[ "${digest}" =~ ${IMAGEVECTOR_SHA256_RE} ]]; then
      rm -f "${err_file}"
      echo "${digest}"
      return 0
    fi
  fi

  rm -f "${err_file}"
  if [[ -n "${last_err}" ]]; then
    echo "::error::Failed to resolve immutable SHA256 digest for ${image_ref}: ${last_err}" >&2
  else
    echo "::error::Failed to resolve immutable SHA256 digest for ${image_ref}" >&2
  fi
  return 1
}

_build_pinned_imagevector_tag() {
  local image_name="$1"
  local image_repo="$2"
  local raw_tag="$3"
  local explicit_digest="${4:-}"

  if [[ -z "${raw_tag}" ]]; then
    echo "::error::Missing tag for ${image_name}" >&2
    return 1
  fi

  local pinned_tag=""
  if [[ "${raw_tag}" == *@* ]]; then
    if [[ ! "${raw_tag}" =~ ${IMAGEVECTOR_PINNED_TAG_RE} ]]; then
      echo "::error::Invalid digest-pinned tag '${raw_tag}' for ${image_name}; expected <semver>@sha256:<64-hex>" >&2
      return 1
    fi
    if [[ -n "${explicit_digest}" ]]; then
      local embedded_digest
      embedded_digest="$(extract_imagevector_digest "${raw_tag}")"
      if [[ "${explicit_digest}" != "${embedded_digest}" ]]; then
        echo "::error::Digest mismatch for ${image_name}: tag carries '${embedded_digest}', but explicit digest is '${explicit_digest}'" >&2
        return 1
      fi
    fi
    pinned_tag="${raw_tag}"
  else
    local digest="${explicit_digest}"
    if [[ -z "${digest}" ]]; then
      if ! digest="$(resolve_image_digest "${image_repo}:${raw_tag}")"; then
        return 1
      fi
    fi
    if [[ ! "${digest}" =~ ${IMAGEVECTOR_SHA256_RE} ]]; then
      echo "::error::Invalid SHA256 digest '${digest}' for ${image_name}; expected sha256:<64-hex>" >&2
      return 1
    fi
    pinned_tag="${raw_tag}@${digest}"
  fi

  if [[ ! "${pinned_tag}" =~ ${IMAGEVECTOR_PINNED_TAG_RE} ]]; then
    echo "::error::Pinned tag '${pinned_tag}' for ${image_name} does not match required format <semver>@sha256:<64-hex>" >&2
    return 1
  fi

  echo "${pinned_tag}"
}

# Updates `imagevector/images.yaml` inside a `gardener-extension-provider-gdc` checkout
# so that `machine-controller-manager-provider-gdch` and `cloud-controller-manager`
# point to the canonical Gardener Release Registry with immutable `<tag>@sha256:<digest>` tags.
#
# Usage:
#   update_extension_imagevector <images_yaml> <mcm_tag> <ccm_tag> [release_registry] [mcm_digest] [ccm_digest]
#
# If `<mcm_tag>` or `<ccm_tag>` already carries `@sha256:<64-hex>`, it is kept as-is.
# Otherwise, the explicit `<mcm_digest>` / `<ccm_digest>` is appended, or resolved
# automatically via `resolve_image_digest` when omitted or empty.
update_extension_imagevector() {
  local images_yaml="$1"
  local mcm_tag="$2"
  local ccm_tag="$3"
  local release_registry="${4:-europe-docker.pkg.dev/gardener-project/releases/gardener/gardener-gdc-ci}"
  local mcm_digest="${5:-}"
  local ccm_digest="${6:-}"

  if [[ ! -f "${images_yaml}" ]]; then
    echo "::error::imagevector file not found at ${images_yaml}" >&2
    return 1
  fi

  local mcm_repo="${release_registry}/machine-controller-manager-provider-gdch"
  local ccm_repo="${release_registry}/cloud-controller-manager-gdch"

  local pinned_mcm_tag pinned_ccm_tag
  pinned_mcm_tag="$(_build_pinned_imagevector_tag "machine-controller-manager-provider-gdch" "${mcm_repo}" "${mcm_tag}" "${mcm_digest}")" || return 1
  pinned_ccm_tag="$(_build_pinned_imagevector_tag "cloud-controller-manager" "${ccm_repo}" "${ccm_tag}" "${ccm_digest}")" || return 1

  MCM_TAG="${pinned_mcm_tag}" \
  CCM_TAG="${pinned_ccm_tag}" \
  MCM_REPO="${mcm_repo}" \
  CCM_REPO="${ccm_repo}" \
  yq -i '
    (.images[] | select(.name == "cloud-controller-manager")) |= (
      .sourceRepository = "github.com/GoogleCloudPlatform/cloud-provider-gdc" |
      .repository = strenv(CCM_REPO) |
      .tag = strenv(CCM_TAG)
    ) |
    (.images[] | select(.name == "machine-controller-manager-provider-gdch")) |= (
      .sourceRepository = "github.com/gardener/machine-controller-manager-provider-gdc" |
      .repository = strenv(MCM_REPO) |
      .tag = strenv(MCM_TAG)
    )
  ' "${images_yaml}"

  local written_mcm_tag written_ccm_tag
  written_mcm_tag="$(read_imagevector_tag "${images_yaml}" "machine-controller-manager-provider-gdch")"
  written_ccm_tag="$(read_imagevector_tag "${images_yaml}" "cloud-controller-manager")"
  if [[ ! "${written_mcm_tag}" =~ ${IMAGEVECTOR_PINNED_TAG_RE} ]]; then
    echo "::error::Updated ${images_yaml} has missing or invalid pinned tag for machine-controller-manager-provider-gdch: '${written_mcm_tag}'" >&2
    return 1
  fi
  if [[ ! "${written_ccm_tag}" =~ ${IMAGEVECTOR_PINNED_TAG_RE} ]]; then
    echo "::error::Updated ${images_yaml} has missing or invalid pinned tag for cloud-controller-manager: '${written_ccm_tag}'" >&2
    return 1
  fi
}

# Reads the raw `.tag` field (including any `@sha256:...` digest) for an image entry
# in `imagevector/images.yaml`.
read_imagevector_tag() {
  local images_yaml="$1"
  local image_name="$2"
  if [[ ! -f "${images_yaml}" ]]; then
    echo ""
    return 0
  fi
  IMAGE_NAME="${image_name}" yq -r '[.images[] | select(.name == strenv(IMAGE_NAME)) | .tag // ""] | .[0] // ""' "${images_yaml}"
}

# Reads the bare SemVer version tag (with any `@sha256:...` digest stripped) for an
# image entry in `imagevector/images.yaml`.
read_imagevector_version() {
  local images_yaml="$1"
  local image_name="$2"
  local raw_tag
  raw_tag="$(read_imagevector_tag "${images_yaml}" "${image_name}")"
  strip_imagevector_digest "${raw_tag}"
}

# Validates `imagevector/images.yaml` before publishing a release.
# Fails closed if:
#   - `cloud-controller-manager` or `machine-controller-manager-provider-gdch` is missing
#     or lacks a valid `<semver>@sha256:<64-hex>` digest-pinned tag, OR
#   - ANY entry in `imagevector/images.yaml` uses `:latest` or `tag: latest`.
validate_imagevector_for_release() {
  local images_yaml="$1"
  if [[ ! -f "${images_yaml}" ]]; then
    echo "::error::imagevector file not found at ${images_yaml}" >&2
    return 1
  fi

  local images_json
  if ! images_json="$(yq -o=json '.images // []' "${images_yaml}" 2>/dev/null)"; then
    echo "::error::Failed to parse imagevector YAML at ${images_yaml}" >&2
    return 1
  fi

  local total_count
  total_count="$(jq 'length' <<< "${images_json}")"
  if [[ "${total_count}" -eq 0 ]]; then
    echo "::error::imagevector file ${images_yaml} contains no image entries" >&2
    return 1
  fi

  local failed=0
  local managed_name
  for managed_name in "cloud-controller-manager" "machine-controller-manager-provider-gdch"; do
    local matched_count
    matched_count="$(jq --arg name "${managed_name}" '[.[] | select(.name == $name)] | length' <<< "${images_json}")"
    if [[ "${matched_count}" -eq 0 ]]; then
      echo "::error::Required release-managed image '${managed_name}' is missing from ${images_yaml}" >&2
      failed=1
      continue
    fi
    while IFS= read -r tag; do
      if [[ ! "${tag}" =~ ${IMAGEVECTOR_PINNED_TAG_RE} ]]; then
        echo "::error::Release-managed image '${managed_name}' in ${images_yaml} has unpinned or invalid tag '${tag}'; expected <semver>@sha256:<64-hex>" >&2
        failed=1
      fi
    done < <(jq -r --arg name "${managed_name}" '.[] | select(.name == $name) | (.tag // "" | tostring)' <<< "${images_json}")
  done

  local latest_violations
  latest_violations="$(jq -r '
    .[] |
    (.name // "<unnamed>") as $name |
    (
      (if ((.tag // "") | tostring | (split("@")[0] // "") | ascii_downcase) == "latest" then "Image \($name) uses mutable tag \(.tag)" else empty end),
      (if ((.repository // "") | tostring | (split("@")[0] // "") | ascii_downcase | endswith(":latest")) then "Image \($name) uses mutable repository \(.repository)" else empty end),
      (if ((.ref // "") | tostring | (split("@")[0] // "") | ascii_downcase | endswith(":latest")) then "Image \($name) uses mutable ref \(.ref)" else empty end)
    )
  ' <<< "${images_json}")"
  if [[ -n "${latest_violations}" ]]; then
    while IFS= read -r violation; do
      [[ -z "${violation}" ]] && continue
      echo "::error::${violation} in ${images_yaml} (\":latest\" is forbidden in releases)" >&2
    done <<< "${latest_violations}"
    failed=1
  fi

  if [[ "${failed}" -ne 0 ]]; then
    return 1
  fi
  return 0
}
