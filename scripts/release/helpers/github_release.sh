#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 Google LLC
#
# SPDX-License-Identifier: Apache-2.0

# Helpers for publishing release tags, GitHub Releases, and post-release
# VERSION / imagevector bump PRs without pushing directly to protected branches.

BOT_COMMIT_AUTHOR_NAME="${BOT_COMMIT_AUTHOR_NAME:-github-actions[bot]}"
BOT_COMMIT_AUTHOR_EMAIL="${BOT_COMMIT_AUTHOR_EMAIL:-41898282+github-actions[bot]@users.noreply.github.com}"

# Verifies that `refs/tags/<release_ver>` in `<work_dir>` either does not exist yet
# or already points to an identical tree as `<target_commit_sha>` (ignoring `VERSION`).
# Fails fast with a `::error::` annotation if a protected release tag already exists
# with different code, preventing wasted multi-hour E2E runs and Stage 8 failures.
verify_release_tag_available() {
  local work_dir="$1"
  local repo_slug="$2"
  local release_ver="$3"
  local target_commit_sha="$4"

  if [[ -z "${release_ver}" ]]; then
    echo "::error::Target release version is empty for ${repo_slug}." >&2
    return 1
  fi

  if ! git -C "${work_dir}" rev-parse -q --verify "refs/tags/${release_ver}" >/dev/null 2>&1; then
    return 0
  fi

  local resolved_target_sha
  resolved_target_sha="$(git -C "${work_dir}" rev-parse --verify "${target_commit_sha}^{commit}" 2>/dev/null || echo "${target_commit_sha}")"

  if git -C "${work_dir}" diff --quiet "refs/tags/${release_ver}" "${resolved_target_sha}" -- . ':!VERSION'; then
    return 0
  fi

  local existing_sha
  existing_sha="$(git -C "${work_dir}" rev-parse "refs/tags/${release_ver}^{commit}" 2>/dev/null || echo "unknown")"
  echo "::error::Tag ${release_ver} already exists on ${repo_slug} at ${existing_sha}, which differs from certified commit ${resolved_target_sha}. Refusing to overwrite protected release tag; bump VERSION (or merge any pending VERSION bump PR) and retry." >&2
  return 1
}

# Stage 1 preflight check for release mode: validates every component scheduled for
# release before building images or running E2E tests.
# Arguments are 4-tuples: <work_dir> <repo_url_or_slug> <release_ver> <needs_release>
# Checks all components so every colliding tag is reported in a single run.
preflight_check_release_tags() {
  if (( $# % 4 != 0 )); then
    echo "::error::preflight_check_release_tags expects arguments in 4-tuples (<work_dir> <repo> <release_ver> <needs_release>)." >&2
    return 1
  fi

  local failed=0
  while [[ $# -ge 4 ]]; do
    local work_dir="$1"
    local repo_ref="$2"
    local release_ver="$3"
    local needs_release="$4"
    shift 4

    if [[ "${needs_release}" != "true" ]]; then
      continue
    fi

    local repo_slug="${repo_ref#https://github.com/}"
    repo_slug="${repo_slug%.git}"

    if ! verify_release_tag_available "${work_dir}" "${repo_slug}" "${release_ver}" "HEAD"; then
      failed=1
    elif git -C "${work_dir}" rev-parse -q --verify "refs/tags/${release_ver}" >/dev/null 2>&1; then
      echo "Tag ${release_ver} already exists on ${repo_slug} with matching content; Stage 8 will reuse it idempotently."
    else
      echo "Tag ${release_ver} is available on ${repo_slug}."
    fi
  done

  return "${failed}"
}

# Ensures `refs/tags/<release_ver>` exists on `<repo_slug>` pointing to `<tag_commit_sha>`.
# - Never pushes to `refs/heads/*` and never force-updates an existing tag (so org tag
#   immutability rulesets such as `Prevent changes on release tags` are respected).
# - If the tag already exists with an identical tree (ignoring `VERSION`), reuses it
#   idempotently (including partial-run tags created directly on top of the same commit).
# - If the tag already exists with different content, fails fast with a clear error.
ensure_release_tag() {
  local work_dir="$1"
  local repo_slug="$2"
  local release_ver="$3"
  local tag_commit_sha="$4"
  local push_token="$5"

  if git -C "${work_dir}" rev-parse -q --verify "refs/tags/${release_ver}" >/dev/null 2>&1; then
    verify_release_tag_available "${work_dir}" "${repo_slug}" "${release_ver}" "${tag_commit_sha}" || return 1
    echo "Tag ${release_ver} already exists on ${repo_slug} with matching content; skipping duplicate tag creation."
    return 0
  fi

  echo "Creating tag ${release_ver} on ${repo_slug} at certified commit ${tag_commit_sha}..."
  local resp
  if ! resp="$(GH_TOKEN="${push_token}" gh api -X POST "repos/${repo_slug}/git/refs" \
      -f "ref=refs/tags/${release_ver}" \
      -f "sha=${tag_commit_sha}" 2>&1)"; then
    echo "::error::Failed to create tag ${release_ver} on ${repo_slug} at ${tag_commit_sha}: ${resp}" >&2
    return 1
  fi
}

# Builds a GitHub GraphQL `createCommitOnBranch` JSON payload from staged files.
# When executed with a GitHub App / installation token (or GITHUB_TOKEN), GitHub signs
# the resulting commit server-side so it carries a Verified signature.
build_create_commit_on_branch_payload() {
  local payload_file="$1"
  local repo_slug="$2"
  local branch="$3"
  local expected_head_oid="$4"
  local headline="$5"
  local body="$6"
  local staged_dir="$7"
  shift 7

  python3 - "${payload_file}" "${repo_slug}" "${branch}" "${expected_head_oid}" "${headline}" "${body}" "${staged_dir}" "$@" <<'PY'
import base64
import json
import os
import sys

payload_file, repo_slug, branch, expected_head_oid, headline, body, staged_dir = sys.argv[1:8]
rel_paths = sorted(set(sys.argv[8:]))

if not rel_paths:
    raise SystemExit("build_create_commit_on_branch_payload requires at least one file path")

additions = []
for rel_path in rel_paths:
    abs_path = os.path.join(staged_dir, rel_path)
    with open(abs_path, "rb") as f:
        additions.append({
            "path": rel_path,
            "contents": base64.b64encode(f.read()).decode("ascii"),
        })

mutation = """mutation($input: CreateCommitOnBranchInput!) {
  createCommitOnBranch(input: $input) {
    commit {
      oid
      url
      signature {
        isValid
      }
    }
  }
}"""

message = {"headline": headline}
if body:
    message["body"] = body

payload = {
    "query": mutation,
    "variables": {
        "input": {
            "branch": {
                "repositoryNameWithOwner": repo_slug,
                "branchName": branch,
            },
            "message": message,
            "fileChanges": {
                "additions": additions,
            },
            "expectedHeadOid": expected_head_oid,
        }
    },
}

with open(payload_file, "w", encoding="utf-8") as f:
    json.dump(payload, f)
PY
}

# Returns 0 if every listed file in `<staged_dir>` already matches the raw file content
# on `<repo_slug>@<branch>`, avoiding redundant commits on idempotent reruns.
remote_files_match() {
  local repo_slug="$1"
  local branch="$2"
  local push_token="$3"
  local staged_dir="$4"
  shift 4

  local tmp_remote
  tmp_remote="$(mktemp)"
  local rel_path
  for rel_path in "$@"; do
    if ! GH_TOKEN="${push_token}" gh api \
        -H "Accept: application/vnd.github.raw+json" \
        "repos/${repo_slug}/contents/${rel_path}?ref=${branch}" \
        > "${tmp_remote}" 2>/dev/null; then
      rm -f "${tmp_remote}"
      return 1
    fi
    if ! cmp -s "${staged_dir}/${rel_path}" "${tmp_remote}"; then
      rm -f "${tmp_remote}"
      return 1
    fi
  done

  rm -f "${tmp_remote}"
  return 0
}

# Opens (or updates) a post-release PR on a non-protected branch (`chore/post-release-bump-<ver>`)
# committing staged `VERSION` and/or `imagevector/images.yaml` updates via GraphQL
# `createCommitOnBranch`.
#
# Non-fatal by design: because images are already promoted, the release tag is already pushed,
# and the GitHub Release is already published when this runs, failures (for example, if the
# configured token is a PAT rather than a GitHub App installation token and an org
# `required_signatures` ruleset rejects unsigned commits) emit an actionable `::warning::`
# instead of blocking Stage 9 OCM descriptor publication.
open_or_update_post_release_bump_pr() {
  local repo_slug="$1"
  local target_branch="$2"
  local release_ver="$3"
  local next_dev_ver="$4"
  local push_token="$5"
  local staged_dir="$6"
  shift 6
  local rel_paths=("$@")

  if [[ ${#rel_paths[@]} -eq 0 ]]; then
    echo "No post-release file updates needed for ${repo_slug} (${release_ver}); skipping bump PR."
    return 0
  fi

  local files_summary
  files_summary="$(IFS=', '; echo "${rel_paths[*]}")"
  local bump_branch="chore/post-release-bump-${release_ver}"

  local headline pr_title
  if [[ -n "${next_dev_ver}" ]]; then
    headline="chore(release): bump VERSION to ${next_dev_ver} after ${release_ver}"
  else
    headline="chore(release): update imagevector for ${release_ver}"
  fi
  pr_title="${headline}"

  local commit_body
  commit_body="$(cat <<EOF
Automated post-release update for ${release_ver}.

Updated files: ${files_summary}

Signed-off-by: ${BOT_COMMIT_AUTHOR_NAME} <${BOT_COMMIT_AUTHOR_EMAIL}>
EOF
)"

  local pr_body_lines=""
  local rel_path
  for rel_path in "${rel_paths[@]}"; do
    if [[ "${rel_path}" == "VERSION" && -n "${next_dev_ver}" ]]; then
      pr_body_lines+="- Bump \`VERSION\` to \`${next_dev_ver}\` after releasing \`${release_ver}\`."$'\n'
    else
      pr_body_lines+="- Update \`${rel_path}\` with the certified image references released in \`${release_ver}\`."$'\n'
    fi
  done

  local pr_body
  pr_body="$(cat <<EOF
**How to categorize this PR?**

/area delivery
/kind task

**What this PR does / why we need it**:
Automated post-release bump PR opened after certifying and tagging \`${release_ver}\`:

${pr_body_lines}
**Which issue(s) this PR fixes**:
Fixes #N/A

**Special notes for your reviewer**:
Opened via PR instead of pushing directly to \`${target_branch}\` to comply with branch protection rulesets.

**Release note**:
\`\`\`other developer
NONE
\`\`\`
EOF
)"

  local base_head_oid
  if ! base_head_oid="$(GH_TOKEN="${push_token}" gh api "repos/${repo_slug}/git/ref/heads/${target_branch}" --jq '.object.sha' 2>&1)" || [[ -z "${base_head_oid}" ]]; then
    echo "::warning::Could not resolve HEAD of ${repo_slug}@${target_branch} for post-release bump PR (${files_summary}): ${base_head_oid}" >&2
    return 0
  fi

  local branch_head_oid=""
  local created_branch="false"
  if branch_head_oid="$(GH_TOKEN="${push_token}" gh api "repos/${repo_slug}/git/ref/heads/${bump_branch}" --jq '.object.sha' 2>/dev/null)" && [[ -n "${branch_head_oid}" ]]; then
    echo "Post-release bump branch ${bump_branch} already exists on ${repo_slug} at ${branch_head_oid}."
  else
    local create_ref_resp
    if ! create_ref_resp="$(GH_TOKEN="${push_token}" gh api -X POST "repos/${repo_slug}/git/refs" \
        -f "ref=refs/heads/${bump_branch}" \
        -f "sha=${base_head_oid}" 2>&1)"; then
      echo "::warning::Failed to create post-release bump branch ${bump_branch} on ${repo_slug} (${files_summary}). Please open a manual PR updating ${files_summary} (next VERSION: ${next_dev_ver:-unchanged}). Error: ${create_ref_resp}" >&2
      return 0
    fi
    branch_head_oid="${base_head_oid}"
    created_branch="true"
  fi

  if remote_files_match "${repo_slug}" "${bump_branch}" "${push_token}" "${staged_dir}" "${rel_paths[@]}"; then
    echo "Post-release bump branch ${bump_branch} on ${repo_slug} already matches desired updates (${files_summary}); skipping duplicate commit."
  else
    local payload_file resp
    payload_file="$(mktemp)"
    build_create_commit_on_branch_payload \
      "${payload_file}" \
      "${repo_slug}" \
      "${bump_branch}" \
      "${branch_head_oid}" \
      "${headline}" \
      "${commit_body}" \
      "${staged_dir}" \
      "${rel_paths[@]}"

    if ! resp="$(GH_TOKEN="${push_token}" gh api graphql --input "${payload_file}" 2>&1)" || \
       ! jq -e '((.errors // []) | length == 0) and ((.data.createCommitOnBranch.commit.oid // "") | length > 0)' <<< "${resp}" >/dev/null 2>&1; then
      rm -f "${payload_file}"
      if [[ "${created_branch}" == "true" ]]; then
        GH_TOKEN="${push_token}" gh api -X DELETE "repos/${repo_slug}/git/refs/heads/${bump_branch}" >/dev/null 2>&1 || true
      fi
      echo "::warning::Failed to commit post-release bump (${files_summary}) to ${repo_slug}@${bump_branch} via GraphQL createCommitOnBranch. Note: org required_signatures rulesets require a GitHub App installation token (e.g. Federated GitHub Access) for GitHub-signed commits. Please open a manual PR updating ${files_summary} (next VERSION: ${next_dev_ver:-unchanged}). Error: ${resp}" >&2
      return 0
    fi
    rm -f "${payload_file}"

    local commit_oid is_valid
    commit_oid="$(jq -r '.data.createCommitOnBranch.commit.oid' <<< "${resp}")"
    is_valid="$(jq -r '.data.createCommitOnBranch.commit.signature.isValid // false' <<< "${resp}")"
    echo "Committed post-release bump to ${repo_slug}@${bump_branch}: ${commit_oid} (verified=${is_valid})."
  fi

  local existing_pr_url=""
  existing_pr_url="$(GH_TOKEN="${push_token}" gh pr list \
    --repo "${repo_slug}" \
    --head "${bump_branch}" \
    --base "${target_branch}" \
    --state open \
    --json url \
    --jq '.[0].url // empty' 2>/dev/null || true)"

  if [[ -n "${existing_pr_url}" ]]; then
    echo "Post-release bump PR already open for ${repo_slug}: ${existing_pr_url}"
    return 0
  fi

  local pr_url
  if ! pr_url="$(GH_TOKEN="${push_token}" gh pr create \
      --repo "${repo_slug}" \
      --base "${target_branch}" \
      --head "${bump_branch}" \
      --title "${pr_title}" \
      --body "${pr_body}" 2>&1)"; then
    echo "::warning::Committed post-release bump on ${repo_slug}@${bump_branch}, but failed to open PR targeting ${target_branch}: ${pr_url}" >&2
    return 0
  fi

  echo "Opened post-release bump PR for ${repo_slug}: ${pr_url}"
}
