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


if __name__ == "__main__":
    unittest.main()
