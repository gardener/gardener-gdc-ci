#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 Google LLC
#
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for release tagging and post-release bump PR helpers in github_release.sh."""

import base64
import json
import os
import stat
import subprocess
import tempfile
import unittest


REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
GITHUB_RELEASE_SH = os.path.join(REPO_ROOT, "scripts", "release", "helpers", "github_release.sh")
STAGE1_BUILD_SH = os.path.join(REPO_ROOT, "scripts", "release", "1-build_and_push_artifacts.sh")
STAGE8_PUBLISH_SH = os.path.join(REPO_ROOT, "scripts", "release", "8-publish_release_artifacts.sh")
RELEASE_WORKFLOW_YAML = os.path.join(REPO_ROOT, ".github", "workflows", "release-pipeline.yaml")


MOCK_GH_SCRIPT = """#!/usr/bin/env python3
import json
import os
import sys

state_dir = os.environ["MOCK_GH_STATE_DIR"]
calls_file = os.path.join(state_dir, "calls.jsonl")
config_file = os.path.join(state_dir, "config.json")
config = json.load(open(config_file, encoding="utf-8")) if os.path.exists(config_file) else {}
args = sys.argv[1:]

record = {"args": args}
if "--input" in args:
    idx = args.index("--input")
    with open(args[idx + 1], encoding="utf-8") as f:
        record["input"] = json.load(f)

with open(calls_file, "a", encoding="utf-8") as f:
    f.write(json.dumps(record) + "\\n")

# gh api -X POST repos/.../git/refs
if args[:3] == ["api", "-X", "POST"] and any("/git/refs" in a for a in args):
    if config.get("fail_create_ref"):
        sys.stderr.write(config["fail_create_ref"] + "\\n")
        sys.exit(1)
    sys.stdout.write(json.dumps({"ref": "created"}) + "\\n")
    sys.exit(0)

# gh api -X DELETE repos/.../git/refs/heads/...
if args[:3] == ["api", "-X", "DELETE"] and any("/git/refs/heads/" in a for a in args):
    sys.stdout.write("")
    sys.exit(0)

# gh api repos/.../git/ref/heads/<branch>
if args[:1] == ["api"] and any("/git/ref/heads/" in a for a in args):
    endpoint = next(a for a in args if "/git/ref/heads/" in a)
    branch = endpoint.split("/git/ref/heads/", 1)[1]
    refs = config.get("heads", {})
    if branch in refs:
        sys.stdout.write(refs[branch] + "\\n")
        sys.exit(0)
    sys.stderr.write("gh: Not Found (HTTP 404)\\n")
    sys.exit(1)

# gh api -H Accept:... repos/.../contents/<path>?ref=<branch>
if args[:1] == ["api"] and any("/contents/" in a for a in args):
    endpoint = next(a for a in args if "/contents/" in a)
    path_and_ref = endpoint.split("/contents/", 1)[1]
    rel_path, ref = path_and_ref.split("?ref=", 1)
    remote_files = config.get("remote_files", {}).get(ref, {})
    if rel_path in remote_files:
        sys.stdout.write(remote_files[rel_path])
        sys.exit(0)
    sys.stderr.write("gh: Not Found (HTTP 404)\\n")
    sys.exit(1)

# gh api graphql --input ...
if args[:2] == ["api", "graphql"]:
    if "graphql_error" in config:
        sys.stdout.write(json.dumps({"errors": [{"message": config["graphql_error"]}]}) + "\\n")
        sys.exit(config.get("graphql_exit", 1))
    sys.stdout.write(json.dumps({
        "data": {
            "createCommitOnBranch": {
                "commit": {
                    "oid": config.get("new_commit_oid", "9999999999999999999999999999999999999999"),
                    "url": "https://github.com/gardener/example/commit/9999999",
                    "signature": {"isValid": config.get("signature_valid", True)},
                }
            }
        }
    }) + "\\n")
    sys.exit(0)

# gh api repos/.../releases/tags/<tag>
if args[:1] == ["api"] and any("/releases/tags/" in a for a in args):
    if config.get("release_api_error"):
        sys.stderr.write(config["release_api_error"] + "\\n")
        sys.exit(1)
    endpoint = next(a for a in args if "/releases/tags/" in a)
    tag = endpoint.split("/releases/tags/", 1)[1]
    rel = config.get("releases_by_tag", {}).get(tag)
    if rel is not None and not rel.get("draft", False):
        sys.stdout.write(json.dumps(rel) + "\\n")
        sys.exit(0)
    sys.stderr.write("gh: Not Found (HTTP 404)\\n")
    sys.exit(1)

# gh api --paginate repos/.../releases?per_page=100
if args[:1] == ["api"] and any("/releases?per_page=" in a for a in args):
    if config.get("release_list_error"):
        sys.stderr.write(config["release_list_error"] + "\\n")
        sys.exit(1)
    pages = config.get("release_pages")
    if pages is not None:
        for page in pages:
            sys.stdout.write(json.dumps(page) + "\\n")
    else:
        sys.stdout.write(json.dumps(list(config.get("releases_by_tag", {}).values())) + "\\n")
    sys.exit(0)

# gh release create / edit / upload
if args[:2] in (["release", "create"], ["release", "edit"], ["release", "upload"]):
    key = f"fail_release_{args[1]}"
    if config.get(key):
        sys.stderr.write(config[key] + "\\n")
        sys.exit(1)
    sys.stdout.write("https://github.com/gardener/example/releases/tag/v0.5.12\\n")
    sys.exit(0)

# gh pr list
if args[:2] == ["pr", "list"]:
    existing = config.get("existing_pr_url", "")
    if existing:
        sys.stdout.write(existing + "\\n")
    sys.exit(0)

# gh pr create
if args[:2] == ["pr", "create"]:
    if config.get("fail_pr_create"):
        sys.stderr.write(config["fail_pr_create"] + "\\n")
        sys.exit(1)
    sys.stdout.write(config.get("created_pr_url", "https://github.com/gardener/example/pull/99") + "\\n")
    sys.exit(0)

sys.stderr.write(f"unexpected gh invocation: {args}\\n")
sys.exit(2)
"""


def _git(repo_dir: str, *args: str) -> str:
    env = os.environ.copy()
    env.update({
        "GIT_AUTHOR_NAME": "Test Author",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test Author",
        "GIT_COMMITTER_EMAIL": "test@example.com",
        "GIT_CONFIG_NOSYSTEM": "1",
    })
    out = subprocess.check_output(
        ["git", "-C", repo_dir, *args],
        env=env,
        stderr=subprocess.STDOUT,
    )
    return out.decode("utf-8").strip()


def _init_repo(repo_dir: str) -> str:
    _git(repo_dir, "init", "-q", "-b", "main")
    _git(repo_dir, "config", "commit.gpgsign", "false")
    _git(repo_dir, "config", "tag.gpgSign", "false")
    with open(os.path.join(repo_dir, "VERSION"), "w", encoding="utf-8") as f:
        f.write("v0.5.10-dev\n")
    with open(os.path.join(repo_dir, "main.go"), "w", encoding="utf-8") as f:
        f.write("package main\n")
    _git(repo_dir, "add", ".")
    _git(repo_dir, "commit", "-q", "-m", "initial commit")
    return _git(repo_dir, "rev-parse", "HEAD")


class GitHubReleaseHelpersTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.bin_dir = os.path.join(self.tmp.name, "bin")
        self.state_dir = os.path.join(self.tmp.name, "state")
        os.makedirs(self.bin_dir)
        os.makedirs(self.state_dir)
        gh_path = os.path.join(self.bin_dir, "gh")
        with open(gh_path, "w", encoding="utf-8") as f:
            f.write(MOCK_GH_SCRIPT)
        os.chmod(gh_path, stat.S_IRWXU)

    def _write_config(self, cfg: dict):
        with open(os.path.join(self.state_dir, "config.json"), "w", encoding="utf-8") as f:
            json.dump(cfg, f)

    def _read_calls(self):
        calls_file = os.path.join(self.state_dir, "calls.jsonl")
        if not os.path.exists(calls_file):
            return []
        with open(calls_file, encoding="utf-8") as f:
            return [json.loads(line) for line in f if line.strip()]

    def _run_bash(self, script: str) -> subprocess.CompletedProcess:
        env = os.environ.copy()
        env["PATH"] = f"{self.bin_dir}:{env['PATH']}"
        env["MOCK_GH_STATE_DIR"] = self.state_dir
        full_script = f'set -euo pipefail\nsource "{GITHUB_RELEASE_SH}"\n{script}\n'
        return subprocess.run(
            ["bash", "-c", full_script],
            env=env,
            capture_output=True,
            text=True,
        )

    def test_ensure_release_tag_creates_new_tag_on_certified_commit(self):
        repo_dir = os.path.join(self.tmp.name, "repo")
        os.makedirs(repo_dir)
        sha = _init_repo(repo_dir)

        res = self._run_bash(
            f'ensure_release_tag "{repo_dir}" "GoogleCloudPlatform/cloud-provider-gdc" "v0.5.8" "{sha}" "tok"'
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        calls = self._read_calls()
        self.assertEqual(len(calls), 1)
        args = calls[0]["args"]
        self.assertIn("repos/GoogleCloudPlatform/cloud-provider-gdc/git/refs", args)
        self.assertIn("ref=refs/tags/v0.5.8", args)
        self.assertIn(f"sha={sha}", args)
        # Never touches refs/heads/*
        self.assertFalse(any("refs/heads/" in a for a in args))

    def test_ensure_release_tag_reuses_matching_orphaned_tag_ignoring_version(self):
        repo_dir = os.path.join(self.tmp.name, "repo")
        os.makedirs(repo_dir)
        main_sha = _init_repo(repo_dir)

        # Simulate orphaned tag v0.5.10 whose only diff from main is VERSION (run 47261529727 state).
        _git(repo_dir, "checkout", "-q", "--detach", main_sha)
        with open(os.path.join(repo_dir, "VERSION"), "w", encoding="utf-8") as f:
            f.write("v0.5.10\n")
        _git(repo_dir, "add", "VERSION")
        _git(repo_dir, "commit", "-q", "-m", "release v0.5.10")
        _git(repo_dir, "tag", "v0.5.10")
        _git(repo_dir, "checkout", "-q", "main")

        res = self._run_bash(
            f'ensure_release_tag "{repo_dir}" "gardener/machine-controller-manager-provider-gdc" "v0.5.10" "{main_sha}" "tok"'
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertIn("skipping duplicate tag creation", res.stdout)
        self.assertEqual(self._read_calls(), [])

    def test_ensure_release_tag_fails_when_existing_tag_differs_in_code(self):
        repo_dir = os.path.join(self.tmp.name, "repo")
        os.makedirs(repo_dir)
        old_sha = _init_repo(repo_dir)
        _git(repo_dir, "tag", "v0.5.10", old_sha)
        with open(os.path.join(repo_dir, "main.go"), "w", encoding="utf-8") as f:
            f.write("package main\n// changed\n")
        _git(repo_dir, "add", "main.go")
        _git(repo_dir, "commit", "-q", "-m", "new feature")
        new_sha = _git(repo_dir, "rev-parse", "HEAD")

        res = self._run_bash(
            f'ensure_release_tag "{repo_dir}" "gardener/machine-controller-manager-provider-gdc" "v0.5.10" "{new_sha}" "tok"'
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("Refusing to overwrite protected release tag", res.stderr)
        self.assertEqual(self._read_calls(), [])

    def test_open_post_release_bump_pr_creates_branch_signed_commit_and_gardener_pr(self):
        base_sha = "1111111111111111111111111111111111111111"
        self._write_config({"heads": {"main": base_sha}})

        staged = os.path.join(self.tmp.name, "staged")
        os.makedirs(os.path.join(staged, "imagevector"))
        with open(os.path.join(staged, "VERSION"), "w", encoding="utf-8") as f:
            f.write("v0.5.12-dev\n")
        with open(os.path.join(staged, "imagevector", "images.yaml"), "w", encoding="utf-8") as f:
            f.write("images:\n- name: cloud-controller-manager\n  tag: v0.5.8\n")

        res = self._run_bash(
            f'open_or_update_post_release_bump_pr '
            f'"gardener/gardener-extension-provider-gdc" "main" "v0.5.11" "v0.5.12-dev" "tok" '
            f'"{staged}" "VERSION" "imagevector/images.yaml"'
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertIn("Opened post-release bump PR", res.stdout)

        calls = self._read_calls()
        # Verify branch creation uses non-protected chore/post-release-bump-* prefix
        post_ref_calls = [c for c in calls if c["args"][:3] == ["api", "-X", "POST"]]
        self.assertEqual(len(post_ref_calls), 1)
        self.assertIn("ref=refs/heads/chore/post-release-bump-v0.5.11", post_ref_calls[0]["args"])
        self.assertIn(f"sha={base_sha}", post_ref_calls[0]["args"])

        # Verify GraphQL createCommitOnBranch payload
        gql_calls = [c for c in calls if c["args"][:2] == ["api", "graphql"]]
        self.assertEqual(len(gql_calls), 1)
        gql_input = gql_calls[0]["input"]["variables"]["input"]
        self.assertEqual(gql_input["branch"]["repositoryNameWithOwner"], "gardener/gardener-extension-provider-gdc")
        self.assertEqual(gql_input["branch"]["branchName"], "chore/post-release-bump-v0.5.11")
        self.assertEqual(gql_input["expectedHeadOid"], base_sha)
        self.assertIn("Signed-off-by: github-actions[bot]", gql_input["message"]["body"])
        additions = {a["path"]: base64.b64decode(a["contents"]).decode("utf-8") for a in gql_input["fileChanges"]["additions"]}
        self.assertEqual(additions["VERSION"], "v0.5.12-dev\n")
        self.assertIn("tag: v0.5.8", additions["imagevector/images.yaml"])

        # Verify PR created with Gardener template targeting main
        pr_calls = [c for c in calls if c["args"][:2] == ["pr", "create"]]
        self.assertEqual(len(pr_calls), 1)
        pr_args = pr_calls[0]["args"]
        body = pr_args[pr_args.index("--body") + 1]
        self.assertIn("**How to categorize this PR?**", body)
        self.assertIn("**Release note**:", body)
        self.assertIn("--base", pr_args)
        self.assertEqual(pr_args[pr_args.index("--base") + 1], "main")

    def test_open_post_release_bump_pr_is_idempotent_when_branch_and_pr_exist(self):
        base_sha = "1111111111111111111111111111111111111111"
        bump_sha = "2222222222222222222222222222222222222222"
        self._write_config({
            "heads": {
                "main": base_sha,
                "chore/post-release-bump-v0.5.10": bump_sha,
            },
            "remote_files": {
                "chore/post-release-bump-v0.5.10": {"VERSION": "v0.5.11-dev\n"},
            },
            "existing_pr_url": "https://github.com/gardener/machine-controller-manager-provider-gdc/pull/77",
        })

        staged = os.path.join(self.tmp.name, "staged")
        os.makedirs(staged)
        with open(os.path.join(staged, "VERSION"), "w", encoding="utf-8") as f:
            f.write("v0.5.11-dev\n")

        res = self._run_bash(
            f'open_or_update_post_release_bump_pr '
            f'"gardener/machine-controller-manager-provider-gdc" "main" "v0.5.10" "v0.5.11-dev" "tok" '
            f'"{staged}" "VERSION"'
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertIn("already matches desired updates", res.stdout)
        self.assertIn("already open", res.stdout)
        calls = self._read_calls()
        self.assertEqual([c for c in calls if c["args"][:2] == ["api", "graphql"]], [])
        self.assertEqual([c for c in calls if c["args"][:2] == ["pr", "create"]], [])

    def test_open_post_release_bump_pr_warns_and_cleans_up_branch_on_signature_error(self):
        base_sha = "1111111111111111111111111111111111111111"
        self._write_config({
            "heads": {"main": base_sha},
            "graphql_error": "GH013: Repository rule violations found: Commits must have verified signatures.",
            "graphql_exit": 0,
        })

        staged = os.path.join(self.tmp.name, "staged")
        os.makedirs(staged)
        with open(os.path.join(staged, "VERSION"), "w", encoding="utf-8") as f:
            f.write("v0.5.11-dev\n")

        res = self._run_bash(
            f'open_or_update_post_release_bump_pr '
            f'"gardener/machine-controller-manager-provider-gdc" "main" "v0.5.10" "v0.5.11-dev" "tok" '
            f'"{staged}" "VERSION"'
        )
        # Non-fatal so certified release and Stage 9 OCM publication are not blocked
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertIn("::warning::", res.stderr)
        self.assertIn("required_signatures", res.stderr)

        calls = self._read_calls()
        del_calls = [c for c in calls if c["args"][:3] == ["api", "-X", "DELETE"]]
        self.assertEqual(len(del_calls), 1)
        self.assertIn(
            "repos/gardener/machine-controller-manager-provider-gdc/git/refs/heads/chore/post-release-bump-v0.5.10",
            del_calls[0]["args"],
        )
        self.assertEqual([c for c in calls if c["args"][:2] == ["pr", "create"]], [])

    def test_verify_release_tag_available_allows_unused_tag(self):
        repo_dir = os.path.join(self.tmp.name, "repo_unused")
        os.makedirs(repo_dir)
        _init_repo(repo_dir)

        res = self._run_bash(
            f'verify_release_tag_available "{repo_dir}" "gardener/machine-controller-manager-provider-gdc" "v0.5.11" "HEAD"'
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertEqual(res.stderr, "")

    def test_verify_release_tag_available_allows_matching_annotated_tag_ignoring_version(self):
        repo_dir = os.path.join(self.tmp.name, "repo_annotated")
        os.makedirs(repo_dir)
        main_sha = _init_repo(repo_dir)

        _git(repo_dir, "checkout", "-q", "--detach", main_sha)
        with open(os.path.join(repo_dir, "VERSION"), "w", encoding="utf-8") as f:
            f.write("v0.5.10\n")
        _git(repo_dir, "add", "VERSION")
        _git(repo_dir, "commit", "-q", "-m", "release v0.5.10")
        _git(repo_dir, "tag", "-a", "v0.5.10", "-m", "Release v0.5.10")
        _git(repo_dir, "checkout", "-q", "main")

        res = self._run_bash(
            f'verify_release_tag_available "{repo_dir}" "gardener/machine-controller-manager-provider-gdc" "v0.5.10" "HEAD"'
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)

    def test_verify_release_tag_available_fails_on_divergent_orphaned_tag(self):
        repo_dir = os.path.join(self.tmp.name, "repo_orphan")
        os.makedirs(repo_dir)
        old_sha = _init_repo(repo_dir)

        # Simulate Dec 4 orphaned tag on an unmerged commit, while main later advances.
        _git(repo_dir, "checkout", "-q", "--detach", old_sha)
        with open(os.path.join(repo_dir, "VERSION"), "w", encoding="utf-8") as f:
            f.write("v0.5.10\n")
        _git(repo_dir, "add", "VERSION")
        _git(repo_dir, "commit", "-q", "-m", "orphaned release v0.5.10")
        orphan_sha = _git(repo_dir, "rev-parse", "HEAD")
        _git(repo_dir, "tag", "v0.5.10", orphan_sha)

        _git(repo_dir, "checkout", "-q", "main")
        with open(os.path.join(repo_dir, "main.go"), "w", encoding="utf-8") as f:
            f.write("package main\n// security fix\n")
        _git(repo_dir, "add", "main.go")
        _git(repo_dir, "commit", "-q", "-m", "security fix")
        head_sha = _git(repo_dir, "rev-parse", "HEAD")

        res = self._run_bash(
            f'verify_release_tag_available "{repo_dir}" "gardener/machine-controller-manager-provider-gdc" "v0.5.10" "HEAD"'
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("::error::Tag v0.5.10 already exists", res.stderr)
        self.assertIn(orphan_sha, res.stderr)
        self.assertIn(head_sha, res.stderr)
        self.assertIn("Refusing to overwrite protected release tag", res.stderr)

    def test_preflight_check_release_tags_passes_for_available_matching_and_skipped(self):
        mcm_dir = os.path.join(self.tmp.name, "mcm_ok")
        ccm_dir = os.path.join(self.tmp.name, "ccm_match")
        ext_dir = os.path.join(self.tmp.name, "ext_skip")
        for d in (mcm_dir, ccm_dir, ext_dir):
            os.makedirs(d)

        _init_repo(mcm_dir)
        ccm_sha = _init_repo(ccm_dir)
        _git(ccm_dir, "tag", "v0.5.8", ccm_sha)

        ext_old = _init_repo(ext_dir)
        _git(ext_dir, "tag", "v0.5.10", ext_old)
        with open(os.path.join(ext_dir, "main.go"), "w", encoding="utf-8") as f:
            f.write("package main\n// ignored because needs_release=false\n")
        _git(ext_dir, "add", "main.go")
        _git(ext_dir, "commit", "-q", "-m", "extra")

        res = self._run_bash(
            f'preflight_check_release_tags '
            f'"{mcm_dir}" "https://github.com/gardener/machine-controller-manager-provider-gdc.git" "v0.5.11" "true" '
            f'"{ccm_dir}" "https://github.com/GoogleCloudPlatform/cloud-provider-gdc.git" "v0.5.8" "true" '
            f'"{ext_dir}" "https://github.com/gardener/gardener-extension-provider-gdc.git" "v0.5.10" "false"'
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertIn("Tag v0.5.11 is available on gardener/machine-controller-manager-provider-gdc.", res.stdout)
        self.assertIn("Tag v0.5.8 already exists on GoogleCloudPlatform/cloud-provider-gdc with matching content", res.stdout)

    def test_preflight_check_release_tags_reports_all_colliding_components(self):
        mcm_dir = os.path.join(self.tmp.name, "mcm_bad")
        ccm_dir = os.path.join(self.tmp.name, "ccm_ok")
        ext_dir = os.path.join(self.tmp.name, "ext_bad")
        for d in (mcm_dir, ccm_dir, ext_dir):
            os.makedirs(d)

        for d, tag in ((mcm_dir, "v0.5.10"), (ext_dir, "v0.5.11")):
            old_sha = _init_repo(d)
            _git(d, "tag", tag, old_sha)
            with open(os.path.join(d, "main.go"), "w", encoding="utf-8") as f:
                f.write("package main\n// newer commit\n")
            _git(d, "add", "main.go")
            _git(d, "commit", "-q", "-m", "newer commit")

        _init_repo(ccm_dir)

        res = self._run_bash(
            f'preflight_check_release_tags '
            f'"{mcm_dir}" "https://github.com/gardener/machine-controller-manager-provider-gdc.git" "v0.5.10" "true" '
            f'"{ccm_dir}" "https://github.com/GoogleCloudPlatform/cloud-provider-gdc.git" "v0.5.8" "true" '
            f'"{ext_dir}" "https://github.com/gardener/gardener-extension-provider-gdc.git" "v0.5.11" "true"'
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("gardener/machine-controller-manager-provider-gdc", res.stderr)
        self.assertIn("gardener/gardener-extension-provider-gdc", res.stderr)
        self.assertIn("Tag v0.5.8 is available on GoogleCloudPlatform/cloud-provider-gdc.", res.stdout)

    def test_stage1_runs_preflight_tag_check_before_building_images(self):
        with open(STAGE1_BUILD_SH, encoding="utf-8") as f:
            content = f.read()
        preflight_idx = content.find("preflight_check_release_tags")
        build_idx = content.find("make -C \"${EXT_DIR}\" docker-images")
        self.assertGreater(preflight_idx, 0, "Stage 1 must invoke preflight_check_release_tags")
        self.assertGreater(build_idx, preflight_idx, "preflight_check_release_tags must run before docker-images build")

    def _make_notes_file(self) -> str:
        notes = os.path.join(self.tmp.name, "notes.md")
        with open(notes, "w", encoding="utf-8") as f:
            f.write("## Release notes\n")
        return notes

    def test_create_github_release_creates_draft_and_normalizes_slug(self):
        notes = self._make_notes_file()
        self._write_config({})
        res = self._run_bash(
            f'create_or_update_github_release '
            f'"github.com/gardener/gardener-extension-provider-gdc" "v0.5.12" "{notes}" "tok" "true"'
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        calls = self._read_calls()
        create_calls = [c for c in calls if c["args"][:2] == ["release", "create"]]
        self.assertEqual(len(create_calls), 1)
        args = create_calls[0]["args"]
        self.assertIn("--draft", args)
        self.assertIn("--verify-tag", args)
        self.assertEqual(args[args.index("--repo") + 1], "gardener/gardener-extension-provider-gdc")

    def test_create_github_release_publishes_directly_when_not_draft(self):
        notes = self._make_notes_file()
        self._write_config({})
        res = self._run_bash(
            f'create_or_update_github_release '
            f'"https://github.com/gardener/machine-controller-manager-provider-gdc.git" "v0.5.12" "{notes}" "tok" "false"'
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        create_calls = [c for c in self._read_calls() if c["args"][:2] == ["release", "create"]]
        self.assertEqual(len(create_calls), 1)
        args = create_calls[0]["args"]
        self.assertNotIn("--draft", args)
        self.assertEqual(args[args.index("--repo") + 1], "gardener/machine-controller-manager-provider-gdc")

    def test_create_github_release_updates_existing_draft_across_pages(self):
        notes = self._make_notes_file()
        self._write_config({
            "release_pages": [
                [{"tag_name": "v0.5.11", "draft": False, "immutable": True, "assets": []}],
                [{"tag_name": "v0.5.12", "draft": True, "immutable": False, "assets": []}],
            ]
        })
        res = self._run_bash(
            f'create_or_update_github_release '
            f'"gardener/gardener-extension-provider-gdc" "v0.5.12" "{notes}" "tok" "true"'
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        calls = self._read_calls()
        self.assertEqual([c for c in calls if c["args"][:2] == ["release", "create"]], [])
        edit_calls = [c for c in calls if c["args"][:2] == ["release", "edit"]]
        self.assertEqual(len(edit_calls), 1)
        self.assertIn("--draft", edit_calls[0]["args"])

    def test_create_github_release_skips_immutable_release_with_warning(self):
        notes = self._make_notes_file()
        self._write_config({
            "releases_by_tag": {
                "v0.5.11": {"tag_name": "v0.5.11", "draft": False, "immutable": True, "assets": []},
            }
        })
        res = self._run_bash(
            f'create_or_update_github_release '
            f'"gardener/gardener-extension-provider-gdc" "v0.5.11" "{notes}" "tok" "true"'
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertIn("::warning::", res.stderr)
        self.assertIn("immutable", res.stderr)
        calls = self._read_calls()
        self.assertEqual([c for c in calls if c["args"][:2] in (["release", "create"], ["release", "edit"])], [])

    def test_create_github_release_publishes_existing_draft_when_draft_disabled(self):
        notes = self._make_notes_file()
        self._write_config({
            "releases_by_tag": {
                "v0.5.12": {"tag_name": "v0.5.12", "draft": True, "immutable": False, "assets": []},
            }
        })
        res = self._run_bash(
            f'create_or_update_github_release '
            f'"gardener/machine-controller-manager-provider-gdc" "v0.5.12" "{notes}" "tok" "false"'
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        edit_calls = [c for c in self._read_calls() if c["args"][:2] == ["release", "edit"]]
        self.assertEqual(len(edit_calls), 1)
        self.assertIn("--draft=false", edit_calls[0]["args"])

    def test_attach_asset_uploads_then_publishes_draft_release(self):
        asset = os.path.join(self.tmp.name, "component-descriptor.yaml")
        with open(asset, "w", encoding="utf-8") as f:
            f.write("component: {}\n")
        self._write_config({
            "releases_by_tag": {
                "v0.5.12": {"tag_name": "v0.5.12", "draft": True, "immutable": False, "assets": []},
            }
        })
        res = self._run_bash(
            f'attach_asset_and_publish_github_release '
            f'"github.com/gardener/gardener-extension-provider-gdc" "v0.5.12" "{asset}" "tok"'
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        release_calls = [c["args"] for c in self._read_calls() if c["args"][:1] == ["release"]]
        self.assertEqual(len(release_calls), 2)
        self.assertEqual(release_calls[0][:2], ["release", "upload"])
        self.assertIn("--clobber", release_calls[0])
        self.assertEqual(release_calls[0][release_calls[0].index("--repo") + 1], "gardener/gardener-extension-provider-gdc")
        self.assertEqual(release_calls[1][:2], ["release", "edit"])
        self.assertIn("--draft=false", release_calls[1])
        self.assertIn("Published GitHub Release v0.5.12", res.stdout)

    def test_attach_asset_warns_and_succeeds_for_immutable_release_without_asset(self):
        asset = os.path.join(self.tmp.name, "component-descriptor.yaml")
        with open(asset, "w", encoding="utf-8") as f:
            f.write("component: {}\n")
        self._write_config({
            "releases_by_tag": {
                "v0.5.11": {"tag_name": "v0.5.11", "draft": False, "immutable": True, "assets": []},
            }
        })
        res = self._run_bash(
            f'attach_asset_and_publish_github_release '
            f'"github.com/gardener/gardener-extension-provider-gdc" "v0.5.11" "{asset}" "tok"'
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertIn("::warning::", res.stderr)
        self.assertIn("immutable", res.stderr)
        self.assertEqual([c for c in self._read_calls() if c["args"][:1] == ["release"]], [])

    def test_attach_asset_skips_quietly_for_immutable_release_with_asset(self):
        asset = os.path.join(self.tmp.name, "component-descriptor.yaml")
        with open(asset, "w", encoding="utf-8") as f:
            f.write("component: {}\n")
        self._write_config({
            "releases_by_tag": {
                "v0.5.12": {
                    "tag_name": "v0.5.12",
                    "draft": False,
                    "immutable": True,
                    "assets": [{"name": "component-descriptor.yaml"}],
                },
            }
        })
        res = self._run_bash(
            f'attach_asset_and_publish_github_release '
            f'"gardener/gardener-extension-provider-gdc" "v0.5.12" "{asset}" "tok"'
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertEqual(res.stderr, "")
        self.assertIn("already contains component-descriptor.yaml", res.stdout)
        self.assertEqual([c for c in self._read_calls() if c["args"][:1] == ["release"]], [])

    def test_attach_asset_uploads_without_publish_for_mutable_published_release(self):
        asset = os.path.join(self.tmp.name, "component-descriptor.yaml")
        with open(asset, "w", encoding="utf-8") as f:
            f.write("component: {}\n")
        self._write_config({
            "releases_by_tag": {
                "v0.5.10": {"tag_name": "v0.5.10", "draft": False, "immutable": False, "assets": []},
            }
        })
        res = self._run_bash(
            f'attach_asset_and_publish_github_release '
            f'"gardener/gardener-extension-provider-gdc" "v0.5.10" "{asset}" "tok"'
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        release_calls = [c["args"] for c in self._read_calls() if c["args"][:1] == ["release"]]
        self.assertEqual(len(release_calls), 1)
        self.assertEqual(release_calls[0][:2], ["release", "upload"])

    def test_attach_asset_fails_on_missing_release_or_api_error(self):
        asset = os.path.join(self.tmp.name, "component-descriptor.yaml")
        with open(asset, "w", encoding="utf-8") as f:
            f.write("component: {}\n")
        self._write_config({})
        res_missing = self._run_bash(
            f'attach_asset_and_publish_github_release '
            f'"gardener/gardener-extension-provider-gdc" "v0.5.99" "{asset}" "tok"'
        )
        self.assertNotEqual(res_missing.returncode, 0)
        self.assertIn("was not found", res_missing.stderr)

        self._write_config({"release_api_error": "gh: Internal Server Error (HTTP 500)"})
        res_err = self._run_bash(
            f'attach_asset_and_publish_github_release '
            f'"gardener/gardener-extension-provider-gdc" "v0.5.12" "{asset}" "tok"'
        )
        self.assertNotEqual(res_err.returncode, 0)
        self.assertIn("HTTP 500", res_err.stderr)

    def test_release_has_ocm_descriptor_or_immutable_states(self):
        cases = [
            ("published_with_asset", {"tag_name": "v1", "draft": False, "immutable": False, "assets": [{"name": "component-descriptor.yaml"}]}, 0),
            ("immutable_without_asset", {"tag_name": "v1", "draft": False, "immutable": True, "assets": []}, 0),
            ("draft_with_asset", {"tag_name": "v1", "draft": True, "immutable": False, "assets": [{"name": "component-descriptor.yaml"}]}, 1),
            ("mutable_without_asset", {"tag_name": "v1", "draft": False, "immutable": False, "assets": []}, 1),
            ("missing", None, 1),
        ]
        for label, rel, expected_rc in cases:
            with self.subTest(label=label):
                cfg = {"releases_by_tag": {"v1": rel}} if rel is not None else {}
                self._write_config(cfg)
                res = self._run_bash(
                    'github_release_has_ocm_descriptor_or_immutable '
                    '"https://github.com/gardener/gardener-extension-provider-gdc.git" "v1" "tok"'
                )
                self.assertEqual(res.returncode, expected_rc, msg=f"stdout={res.stdout} stderr={res.stderr}")

    def test_stage8_and_workflow_wire_draft_release_before_publish(self):
        with open(STAGE8_PUBLISH_SH, encoding="utf-8") as f:
            stage8 = f.read()
        self.assertEqual(stage8.count('CREATE_GITHUB_RELEASE_AS_DRAFT="true"'), 1)
        self.assertIn('CREATE_GITHUB_RELEASE_AS_DRAFT="true" tag_and_bump_gdc_repository', stage8)
        self.assertIn("create_or_update_github_release", stage8)

        with open(RELEASE_WORKFLOW_YAML, encoding="utf-8") as f:
            workflow = f.read()
        self.assertIn("steps.ocm_publish.outcome == 'success'", workflow)
        self.assertIn("attach_asset_and_publish_github_release", workflow)


if __name__ == "__main__":
    unittest.main()
