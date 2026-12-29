#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 Google LLC
#
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for imagevector digest-pinning helpers and release-script integration."""

import base64
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[3]
IMAGEVECTOR_SH = REPO_ROOT / "scripts" / "release" / "helpers" / "imagevector.sh"
GITHUB_RELEASE_SH = REPO_ROOT / "scripts" / "release" / "helpers" / "github_release.sh"
BUILD_SCRIPT = REPO_ROOT / "scripts" / "release" / "1-build_and_push_artifacts.sh"
TEST_SCRIPT = REPO_ROOT / "scripts" / "release" / "6-test_shoot.sh"
PUBLISH_SCRIPT = REPO_ROOT / "scripts" / "release" / "8-publish_release_artifacts.sh"

DIGEST_CCM = "sha256:" + "9d3e66c0" * 8
DIGEST_MCM = "sha256:" + "fe61de4d" * 8
DIGEST_ALT = "sha256:" + "1234abcd" * 8
DIGEST_CSI = "sha256:" + "c51d16e5" * 8

BUILD_FN_NAMES = ("ext_imagevector_is_out_of_sync", "ext_csi_imagevector_is_out_of_sync")

# CSI images as the pipeline tests them: image vector name, pipeline configuration key,
# image name and tag.
CSI_IMAGES = (
    ("csi-driver", "csiDriver", "kvcsi-driver-gdch", "v0.0.0-gke.45"),
    ("csi-provisioner", "csiProvisioner", "csi-provisioner", "v6.0.1-gdcag.9"),
    ("csi-attacher", "csiAttacher", "csi-attacher", "v4.8.1-gdcag.8"),
    ("csi-resizer", "csiResizer", "csi-resizer", "v1.13.2-gdcag.7"),
    ("csi-snapshotter", "csiSnapshotter", "csi-snapshotter", "v8.2.1-gdcag.10"),
    ("csi-snapshot-controller", "csiSnapshotController", "snapshot-controller", "v8.5.0-gke.30"),
    ("csi-liveness-probe", "csiLivenessProbe", "livenessprobe", "v2.9.0-gke.1"),
    ("csi-node-driver-registrar", "csiNodeDriverRegistrar", "csi-node-driver-registrar", "v2.13.0-gke.21"),
)
# The pipeline tests the images from one registry path and the image vector lists them
# under another one; only the image name has to be the same.
CSI_TESTED_REGISTRY = "harbor.org.internal/library/private-cloud-staging"
CSI_LISTED_REGISTRY = "harbor.org.internal/library/kvcsi"


def make_executable(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def csi_images_yaml_entries(tags: dict[str, str] | None = None) -> str:
    """Image vector entries of all CSI images; `tags` overrides the tag per image vector name."""
    tags = tags or {}
    return "".join(
        f"- name: {name}\n  repository: {CSI_LISTED_REGISTRY}/{image}\n  tag: {tags.get(name, 'v0.0.1')}\n"
        for name, _, image, _ in CSI_IMAGES
    )


def csi_image_digests(overrides: dict[str, dict | None] | None = None) -> str:
    """Content of the CSI image digests file; `overrides` changes or drops (None) an image."""
    overrides = overrides or {}
    images = []
    for name, _, image, tag in CSI_IMAGES:
        if name in overrides and overrides[name] is None:
            continue
        entry = {"name": name, "repository": f"{CSI_TESTED_REGISTRY}/{image}", "tag": tag, "digest": DIGEST_CSI}
        entry.update(overrides.get(name, {}))
        images.append(entry)
    return json.dumps({"images": images})


def csi_pipeline_config(tags: dict[str, str] | None = None) -> str:
    """Pipeline configuration with `.gardener.csiImages`; `tags` overrides the tag per image vector name."""
    tags = tags or {}
    lines = ["gardener:", "  csiImages:"]
    for name, key, image, tag in CSI_IMAGES:
        lines += [f"    {key}:", f"      repository: {CSI_TESTED_REGISTRY}/{image}", f'      tag: "{tags.get(name, tag)}"']
    return "\n".join(lines) + "\n"


def sample_images_yaml(
    ccm_tag: str,
    mcm_tag: str,
    extra_entries: str = "",
    csi_entries: str | None = None,
) -> str:
    base = textwrap.dedent(
        f"""\
        images:
          - name: cloud-controller-manager
            repository: europe-docker.pkg.dev/gardener-project/releases/gardener/gardener-gdc-ci/cloud-controller-manager-gdch
            tag: {ccm_tag}
            sourceRepository: github.com/GoogleCloudPlatform/cloud-provider-gdc
          - name: machine-controller-manager-provider-gdch
            repository: europe-docker.pkg.dev/gardener-project/releases/gardener/gardener-gdc-ci/machine-controller-manager-provider-gdch
            tag: {mcm_tag}
            sourceRepository: github.com/gardener/machine-controller-manager-provider-gdc
        """
    )
    if csi_entries is None:
        csi_entries = "- name: csi-driver\n  repository: placeholder.gdch.test/gardener/csi-driver\n  tag: v1\n"
    base += textwrap.indent(csi_entries, "  ")
    if extra_entries:
        base += textwrap.indent(textwrap.dedent(extra_entries), "  ")
    return base


class ImageVectorHelpersTest(unittest.TestCase):
    def _run_bash(
        self,
        body: str,
        extra_env: dict[str, str] | None = None,
        prepend_path: Path | None = None,
        isolated_path_dir: Path | None = None,
    ) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        if isolated_path_dir is not None:
            env["PATH"] = str(isolated_path_dir)
        elif prepend_path is not None:
            env["PATH"] = f"{prepend_path}:{env.get('PATH', '')}"
        if extra_env:
            env.update(extra_env)
        script = f'set -euo pipefail\nsource "{IMAGEVECTOR_SH}"\n{body}\n'
        bash_bin = shutil.which("bash") or "/bin/bash"
        return subprocess.run(
            [bash_bin, "-c", script],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )

    def _populate_minimal_bin(self, bin_dir: Path, tools: tuple[str, ...]) -> None:
        for tool in ("bash", "env") + tools:
            resolved = shutil.which(tool)
            if resolved:
                target = bin_dir / tool
                if not target.exists():
                    target.symlink_to(resolved)

    def test_strip_and_extract_imagevector_digest(self):
        cases = [
            ("v0.5.7", "v0.5.7", ""),
            ("v0.5.7-rc.1", "v0.5.7-rc.1", ""),
            (f"v0.5.7@{DIGEST_CCM}", "v0.5.7", DIGEST_CCM),
            (f"v0.5.7-rc.1@{DIGEST_MCM}", "v0.5.7-rc.1", DIGEST_MCM),
            (DIGEST_CCM, "", DIGEST_CCM),
            (f"@{DIGEST_CCM}", "", DIGEST_CCM),
            ("v0.5.7@sha256:short", "v0.5.7", ""),
            ("v0.5.7@sha256:" + "A" * 64, "v0.5.7", ""),
            ("", "", ""),
        ]
        for raw, expected_ver, expected_digest in cases:
            with self.subTest(raw=raw):
                res_strip = self._run_bash(f'strip_imagevector_digest "{raw}"')
                self.assertEqual(res_strip.returncode, 0, msg=res_strip.stderr)
                self.assertEqual(res_strip.stdout.strip(), expected_ver)

                res_extract = self._run_bash(f'extract_imagevector_digest "{raw}"')
                self.assertEqual(res_extract.returncode, 0, msg=res_extract.stderr)
                self.assertEqual(res_extract.stdout.strip(), expected_digest)

    def test_resolve_image_digest_uses_docker_buildx_without_insecure_flags(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            bin_dir = Path(tmpdir) / "bin"
            bin_dir.mkdir()
            args_log = Path(tmpdir) / "docker_args.txt"
            make_executable(
                bin_dir / "docker",
                textwrap.dedent(
                    f"""\
                    #!/usr/bin/env bash
                    printf '%s\\n' "$*" > "{args_log}"
                    for arg in "$@"; do
                      if [[ "$arg" == *insecure* || "$arg" == "-k" ]]; then
                        echo "insecure flag forbidden" >&2
                        exit 99
                      fi
                    done
                    if [[ "$1" == "buildx" && "$2" == "imagetools" && "$3" == "inspect" ]]; then
                      printf '%s' "{DIGEST_CCM}"
                      exit 0
                    fi
                    exit 1
                    """
                ),
            )
            res = self._run_bash(
                'resolve_image_digest "europe-docker.pkg.dev/gardener-project/releases/gardener/gardener-gdc-ci/cloud-controller-manager-gdch:v0.5.7"',
                prepend_path=bin_dir,
            )
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            self.assertEqual(res.stdout.strip(), DIGEST_CCM)
            recorded = args_log.read_text(encoding="utf-8")
            self.assertIn("buildx imagetools inspect", recorded)
            self.assertNotIn("insecure", recorded)
            self.assertNotIn(" -k", recorded)

    def test_resolve_image_digest_falls_back_to_crane_and_skopeo(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            bin_dir = Path(tmpdir) / "bin"
            bin_dir.mkdir()
            self._populate_minimal_bin(
                bin_dir, ("mktemp", "rm", "cat", "tr", "awk", "sha256sum", "shasum")
            )
            # docker fails; crane succeeds
            make_executable(
                bin_dir / "docker",
                "#!/usr/bin/env bash\necho 'buildx unavailable' >&2\nexit 1\n",
            )
            make_executable(
                bin_dir / "crane",
                textwrap.dedent(
                    f"""\
                    #!/usr/bin/env bash
                    for arg in "$@"; do
                      if [[ "$arg" == *insecure* || "$arg" == "-k" ]]; then
                        exit 99
                      fi
                    done
                    if [[ "$1" == "digest" ]]; then
                      echo "{DIGEST_MCM}"
                      exit 0
                    fi
                    exit 1
                    """
                ),
            )
            res = self._run_bash(
                'resolve_image_digest "registry.example/mcm:v0.5.9"',
                isolated_path_dir=bin_dir,
            )
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            self.assertEqual(res.stdout.strip(), DIGEST_MCM)

            # Now make crane fail too and verify skopeo --raw fallback hashes the manifest
            make_executable(
                bin_dir / "crane",
                "#!/usr/bin/env bash\necho 'crane failed' >&2\nexit 1\n",
            )
            raw_manifest = '{"schemaVersion":2,"mediaType":"application/vnd.oci.image.index.v1+json","manifests":[]}'
            expected_skopeo_digest = "sha256:" + hashlib.sha256(raw_manifest.encode("utf-8")).hexdigest()
            make_executable(
                bin_dir / "skopeo",
                textwrap.dedent(
                    f"""\
                    #!/usr/bin/env bash
                    for arg in "$@"; do
                      if [[ "$arg" == *insecure* || "$arg" == *tls-verify=false* || "$arg" == "-k" ]]; then
                        exit 99
                      fi
                    done
                    if [[ "$1" == "inspect" && "$2" == "--raw" && "$3" == docker://* ]]; then
                      printf '%s' '{raw_manifest}'
                      exit 0
                    fi
                    exit 1
                    """
                ),
            )
            res_skopeo = self._run_bash(
                'resolve_image_digest "registry.example/mcm:v0.5.9"',
                isolated_path_dir=bin_dir,
            )
            self.assertEqual(res_skopeo.returncode, 0, msg=res_skopeo.stderr)
            self.assertEqual(res_skopeo.stdout.strip(), expected_skopeo_digest)

    def test_resolve_image_digest_fails_closed_on_error_or_malformed_digest(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            bin_dir = Path(tmpdir) / "bin"
            bin_dir.mkdir()
            self._populate_minimal_bin(bin_dir, ("mktemp", "rm", "cat", "tr"))
            make_executable(
                bin_dir / "docker",
                "#!/usr/bin/env bash\necho 'sha256:not-64-hex'\nexit 0\n",
            )
            res = self._run_bash(
                'resolve_image_digest "registry.example/ccm:v0.5.7"',
                isolated_path_dir=bin_dir,
            )
            self.assertNotEqual(res.returncode, 0)
            self.assertEqual(res.stdout.strip(), "")
            self.assertIn("::error::", res.stderr)

            res_empty = self._run_bash('resolve_image_digest ""', isolated_path_dir=bin_dir)
            self.assertNotEqual(res_empty.returncode, 0)
            self.assertIn("::error::", res_empty.stderr)

    @unittest.skipUnless(shutil.which("yq") and shutil.which("jq"), "requires yq and jq")
    def test_update_extension_imagevector_with_explicit_and_resolved_and_prepinned_tags(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            images_yaml = root / "images.yaml"
            registry = "europe-docker.pkg.dev/gardener-project/releases/gardener/gardener-gdc-ci"

            # 1. Explicit digests
            images_yaml.write_text(sample_images_yaml("v0.5.6", "v0.5.8"), encoding="utf-8")
            res = self._run_bash(
                f'update_extension_imagevector "{images_yaml}" "v0.5.9" "v0.5.7" "{registry}" "{DIGEST_MCM}" "{DIGEST_CCM}"'
            )
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            self.assertEqual(
                self._run_bash(f'read_imagevector_tag "{images_yaml}" "cloud-controller-manager"').stdout.strip(),
                f"v0.5.7@{DIGEST_CCM}",
            )
            self.assertEqual(
                self._run_bash(f'read_imagevector_version "{images_yaml}" "cloud-controller-manager"').stdout.strip(),
                "v0.5.7",
            )
            self.assertEqual(
                self._run_bash(
                    f'read_imagevector_tag "{images_yaml}" "machine-controller-manager-provider-gdch"'
                ).stdout.strip(),
                f"v0.5.9@{DIGEST_MCM}",
            )
            self.assertEqual(
                self._run_bash(
                    f'read_imagevector_version "{images_yaml}" "machine-controller-manager-provider-gdch"'
                ).stdout.strip(),
                "v0.5.9",
            )

            # 2. Automatic resolution via stubbed docker when digest args are omitted
            bin_dir = root / "bin"
            bin_dir.mkdir()
            make_executable(
                bin_dir / "docker",
                textwrap.dedent(
                    f"""\
                    #!/usr/bin/env bash
                    ref="${{@: -1}}"
                    case "$ref" in
                      *machine-controller-manager-provider-gdch:v0.6.0) printf '%s' "{DIGEST_MCM}" ;;
                      *cloud-controller-manager-gdch:v0.6.1) printf '%s' "{DIGEST_CCM}" ;;
                      *) echo "unexpected ref: $ref" >&2; exit 1 ;;
                    esac
                    """
                ),
            )
            images_yaml.write_text(sample_images_yaml("v0.5.6", "v0.5.8"), encoding="utf-8")
            res_auto = self._run_bash(
                f'update_extension_imagevector "{images_yaml}" "v0.6.0" "v0.6.1" "{registry}"',
                prepend_path=bin_dir,
            )
            self.assertEqual(res_auto.returncode, 0, msg=res_auto.stderr)
            self.assertEqual(
                self._run_bash(f'read_imagevector_tag "{images_yaml}" "cloud-controller-manager"').stdout.strip(),
                f"v0.6.1@{DIGEST_CCM}",
            )
            self.assertEqual(
                self._run_bash(
                    f'read_imagevector_tag "{images_yaml}" "machine-controller-manager-provider-gdch"'
                ).stdout.strip(),
                f"v0.6.0@{DIGEST_MCM}",
            )

            # 3. Pre-pinned <tag>@sha256:<hex> tags preserved as-is without calling docker
            make_executable(
                bin_dir / "docker",
                "#!/usr/bin/env bash\necho 'docker should not be called' >&2\nexit 1\n",
            )
            images_yaml.write_text(sample_images_yaml("v0.5.6", "v0.5.8"), encoding="utf-8")
            res_prepinned = self._run_bash(
                f'update_extension_imagevector "{images_yaml}" "v0.7.0@{DIGEST_MCM}" "v0.7.1@{DIGEST_CCM}" "{registry}"',
                prepend_path=bin_dir,
            )
            self.assertEqual(res_prepinned.returncode, 0, msg=res_prepinned.stderr)
            self.assertEqual(
                self._run_bash(f'read_imagevector_tag "{images_yaml}" "cloud-controller-manager"').stdout.strip(),
                f"v0.7.1@{DIGEST_CCM}",
            )

    @unittest.skipUnless(shutil.which("yq") and shutil.which("jq"), "requires yq and jq")
    def test_update_extension_imagevector_fails_closed_on_missing_or_invalid_digest(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            images_yaml = root / "images.yaml"
            registry = "registry.example/gardener"
            bin_dir = root / "bin"
            bin_dir.mkdir()
            self._populate_minimal_bin(bin_dir, ("yq", "jq", "mktemp", "rm", "cat", "tr"))
            make_executable(
                bin_dir / "docker",
                "#!/usr/bin/env bash\necho 'registry unreachable' >&2\nexit 1\n",
            )

            images_yaml.write_text(sample_images_yaml("v0.5.6", "v0.5.8"), encoding="utf-8")
            original = images_yaml.read_text(encoding="utf-8")

            # Resolution fails when digest omitted
            res_unresolved = self._run_bash(
                f'update_extension_imagevector "{images_yaml}" "v0.5.9" "v0.5.7" "{registry}"',
                isolated_path_dir=bin_dir,
            )
            self.assertNotEqual(res_unresolved.returncode, 0)
            self.assertIn("::error::", res_unresolved.stderr)
            self.assertEqual(images_yaml.read_text(encoding="utf-8"), original)

            # Malformed explicit digest
            res_bad_digest = self._run_bash(
                f'update_extension_imagevector "{images_yaml}" "v0.5.9" "v0.5.7" "{registry}" "sha256:1234" "{DIGEST_CCM}"'
            )
            self.assertNotEqual(res_bad_digest.returncode, 0)
            self.assertEqual(images_yaml.read_text(encoding="utf-8"), original)

            # Conflicting embedded and explicit digest
            res_mismatch = self._run_bash(
                f'update_extension_imagevector "{images_yaml}" "v0.5.9@{DIGEST_MCM}" "v0.5.7@{DIGEST_CCM}" "{registry}" "{DIGEST_ALT}" "{DIGEST_CCM}"'
            )
            self.assertNotEqual(res_mismatch.returncode, 0)
            self.assertIn("Digest mismatch", res_mismatch.stderr)

            # Mutable non-SemVer tag rejected even with valid digest
            res_latest = self._run_bash(
                f'update_extension_imagevector "{images_yaml}" "latest" "v0.5.7" "{registry}" "{DIGEST_MCM}" "{DIGEST_CCM}"'
            )
            self.assertNotEqual(res_latest.returncode, 0)

    @unittest.skipUnless(shutil.which("yq") and shutil.which("jq"), "requires yq and jq")
    def test_validate_imagevector_for_release(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            images_yaml = Path(tmpdir) / "images.yaml"

            # Valid digest-pinned CCM and MCM with non-latest placeholder CSI image
            images_yaml.write_text(
                sample_images_yaml(f"v0.5.7@{DIGEST_CCM}", f"v0.5.9@{DIGEST_MCM}"),
                encoding="utf-8",
            )
            res_ok = self._run_bash(f'validate_imagevector_for_release "{images_yaml}"')
            self.assertEqual(res_ok.returncode, 0, msg=res_ok.stderr)

            # Unpinned CCM fails closed
            images_yaml.write_text(
                sample_images_yaml("v0.5.7", f"v0.5.9@{DIGEST_MCM}"),
                encoding="utf-8",
            )
            res_unpinned_ccm = self._run_bash(f'validate_imagevector_for_release "{images_yaml}"')
            self.assertNotEqual(res_unpinned_ccm.returncode, 0)
            self.assertIn("cloud-controller-manager", res_unpinned_ccm.stderr)

            # Unpinned MCM fails closed
            images_yaml.write_text(
                sample_images_yaml(f"v0.5.7@{DIGEST_CCM}", "v0.5.9"),
                encoding="utf-8",
            )
            res_unpinned_mcm = self._run_bash(f'validate_imagevector_for_release "{images_yaml}"')
            self.assertNotEqual(res_unpinned_mcm.returncode, 0)
            self.assertIn("machine-controller-manager-provider-gdch", res_unpinned_mcm.stderr)

            # Missing managed entry fails closed
            images_yaml.write_text(
                textwrap.dedent(
                    f"""\
                    images:
                      - name: cloud-controller-manager
                        repository: registry.example/ccm
                        tag: v0.5.7@{DIGEST_CCM}
                    """
                ),
                encoding="utf-8",
            )
            res_missing = self._run_bash(f'validate_imagevector_for_release "{images_yaml}"')
            self.assertNotEqual(res_missing.returncode, 0)
            self.assertIn("machine-controller-manager-provider-gdch", res_missing.stderr)

            # Any `:latest` or `tag: latest` entry fails closed
            latest_cases = [
                "- name: csi-provisioner\n  repository: placeholder.gdch.test/csi-provisioner\n  tag: latest\n",
                "- name: csi-provisioner\n  repository: placeholder.gdch.test/csi-provisioner\n  tag: LATEST\n",
                f"- name: csi-provisioner\n  repository: placeholder.gdch.test/csi-provisioner\n  tag: latest@{DIGEST_ALT}\n",
                "- name: csi-provisioner\n  repository: placeholder.gdch.test/csi-provisioner:latest\n  tag: v1\n",
                "- name: csi-provisioner\n  ref: placeholder.gdch.test/csi-provisioner:latest\n",
            ]
            for extra in latest_cases:
                with self.subTest(extra=extra):
                    images_yaml.write_text(
                        sample_images_yaml(
                            f"v0.5.7@{DIGEST_CCM}",
                            f"v0.5.9@{DIGEST_MCM}",
                            extra_entries=extra,
                        ),
                        encoding="utf-8",
                    )
                    res_latest = self._run_bash(f'validate_imagevector_for_release "{images_yaml}"')
                    self.assertNotEqual(res_latest.returncode, 0)
                    self.assertIn("latest", res_latest.stderr.lower())

    @unittest.skipUnless(shutil.which("yq") and shutil.which("jq"), "requires yq and jq")
    def test_stage1_ext_imagevector_is_out_of_sync(self):
        build_text = BUILD_SCRIPT.read_text(encoding="utf-8")
        fn_body = build_text.split("ext_imagevector_is_out_of_sync() {", 1)[1].split(
            "\next_release_has_ocm_descriptor()", 1
        )[0]

        def check_out_of_sync(images_yaml: Path, expected_mcm: str, expected_ccm: str) -> bool:
            res = self._run_bash(
                "ext_imagevector_is_out_of_sync() {"
                + fn_body
                + f'\nif ext_imagevector_is_out_of_sync "{images_yaml}" "{expected_mcm}" "{expected_ccm}"; then\n'
                + '  echo "out_of_sync"\nelse\n  echo "in_sync"\nfi\n'
            )
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            return res.stdout.strip() == "out_of_sync"

        with tempfile.TemporaryDirectory() as tmpdir:
            images_yaml = Path(tmpdir) / "images.yaml"

            # Matching SemVer + valid SHA256 digests => in sync
            images_yaml.write_text(
                sample_images_yaml(f"v0.5.7@{DIGEST_CCM}", f"v0.5.9@{DIGEST_MCM}"),
                encoding="utf-8",
            )
            self.assertFalse(check_out_of_sync(images_yaml, "v0.5.9", "v0.5.7"))

            # Matching SemVer but unpinned MCM => out of sync (forces upgrade to digest-pinned tag)
            images_yaml.write_text(
                sample_images_yaml(f"v0.5.7@{DIGEST_CCM}", "v0.5.9"),
                encoding="utf-8",
            )
            self.assertTrue(check_out_of_sync(images_yaml, "v0.5.9", "v0.5.7"))

            # Matching SemVer but unpinned CCM => out of sync
            images_yaml.write_text(
                sample_images_yaml("v0.5.7", f"v0.5.9@{DIGEST_MCM}"),
                encoding="utf-8",
            )
            self.assertTrue(check_out_of_sync(images_yaml, "v0.5.9", "v0.5.7"))

            # Matching SemVer with malformed digest => out of sync
            images_yaml.write_text(
                sample_images_yaml(f"v0.5.7@{DIGEST_CCM}", "v0.5.9@sha256:bad"),
                encoding="utf-8",
            )
            self.assertTrue(check_out_of_sync(images_yaml, "v0.5.9", "v0.5.7"))

            # Digest-pinned but older SemVer => out of sync
            images_yaml.write_text(
                sample_images_yaml(f"v0.5.6@{DIGEST_CCM}", f"v0.5.9@{DIGEST_MCM}"),
                encoding="utf-8",
            )
            self.assertTrue(check_out_of_sync(images_yaml, "v0.5.9", "v0.5.7"))

    def test_update_extension_imagevector_csi_pins_tags_and_keeps_repositories(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            images_yaml = Path(tmpdir) / "images.yaml"
            digests_file = Path(tmpdir) / "csi-image-digests.json"
            images_yaml.write_text(
                sample_images_yaml(f"v0.5.7@{DIGEST_CCM}", f"v0.5.9@{DIGEST_MCM}", csi_entries=csi_images_yaml_entries()),
                encoding="utf-8",
            )
            digests_file.write_text(csi_image_digests(), encoding="utf-8")

            # The digests file is taken from the argument or from CSI_IMAGE_DIGESTS_FILE.
            for body, env in (
                (f'update_extension_imagevector_csi "{images_yaml}" "{digests_file}"', None),
                (f'update_extension_imagevector_csi "{images_yaml}"', {"CSI_IMAGE_DIGESTS_FILE": str(digests_file)}),
            ):
                res = self._run_bash(body, extra_env=env)
                self.assertEqual(res.returncode, 0, msg=res.stderr)
                for name, _, image, tag in CSI_IMAGES:
                    with self.subTest(image=name):
                        self.assertEqual(
                            self._run_bash(f'read_imagevector_tag "{images_yaml}" "{name}"').stdout.strip(),
                            f"{tag}@{DIGEST_CSI}",
                        )
                        # Only the tag is written: the repository stays the one of the image vector.
                        self.assertEqual(
                            self._run_bash(f'read_imagevector_repository "{images_yaml}" "{name}"').stdout.strip(),
                            f"{CSI_LISTED_REGISTRY}/{image}",
                        )

            # Other entries are left alone, and the result passes the release validation.
            self.assertEqual(
                self._run_bash(f'read_imagevector_tag "{images_yaml}" "cloud-controller-manager"').stdout.strip(),
                f"v0.5.7@{DIGEST_CCM}",
            )
            res_valid = self._run_bash(f'validate_imagevector_for_release "{images_yaml}"')
            self.assertEqual(res_valid.returncode, 0, msg=res_valid.stderr)

    def test_update_extension_imagevector_csi_fails_closed_and_leaves_file_untouched(self):
        listed = csi_images_yaml_entries()
        provisioner = f"- name: csi-provisioner\n  repository: {CSI_LISTED_REGISTRY}/csi-provisioner\n  tag: v0.0.1\n"
        cases = {
            # name: (digests file content or None, image vector CSI entries, expected error)
            "no digests file": (None, listed, "not found"),
            "empty digests file": ("", listed, "not found"),
            "digests file is not JSON": ("not json", listed, "is not valid"),
            "digests file without images": ('{"images": null}', listed, "is not valid"),
            "an image was not tested": (csi_image_digests({"csi-resizer": None}), listed, "exactly one digest for csi-resizer, found 0"),
            "an image without digest": (csi_image_digests({"csi-resizer": {"digest": ""}}), listed, "invalid tag or digest for csi-resizer"),
            "an image with a malformed digest": (
                csi_image_digests({"csi-resizer": {"digest": "sha256:1234"}}), listed, "invalid tag or digest for csi-resizer"),
            "an image with a mutable tag": (
                csi_image_digests({"csi-resizer": {"tag": "latest"}}), listed, "invalid tag or digest for csi-resizer"),
            "the image vector lacks an image": (
                csi_image_digests(), listed.replace(provisioner, ""), "must list csi-provisioner exactly once, found 0"),
            "the image vector lists an image twice": (
                csi_image_digests(), listed + provisioner, "must list csi-provisioner exactly once, found 2"),
            "the image vector lists another image": (
                csi_image_digests(),
                listed.replace(f"{CSI_LISTED_REGISTRY}/csi-provisioner", "placeholder.gdch.test/gardener/origin-csi-external-provisioner"),
                "csi-provisioner: the tested image",
            ),
            "the tested image has no repository": (
                csi_image_digests({"csi-resizer": {"repository": ""}}), listed, "csi-resizer: the tested image"),
        }
        for case, (digests, csi_entries, expected_error) in cases.items():
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmpdir:
                images_yaml = Path(tmpdir) / "images.yaml"
                digests_file = Path(tmpdir) / "csi-image-digests.json"
                original = sample_images_yaml(f"v0.5.7@{DIGEST_CCM}", f"v0.5.9@{DIGEST_MCM}", csi_entries=csi_entries)
                images_yaml.write_text(original, encoding="utf-8")
                if digests is not None:
                    digests_file.write_text(digests, encoding="utf-8")

                res = self._run_bash(f'update_extension_imagevector_csi "{images_yaml}" "{digests_file}"')
                self.assertNotEqual(res.returncode, 0)
                self.assertIn(expected_error, res.stderr)
                self.assertEqual(images_yaml.read_text(encoding="utf-8"), original)

        # Without an argument and without CSI_IMAGE_DIGESTS_FILE there is nothing to pin from.
        with tempfile.TemporaryDirectory() as tmpdir:
            images_yaml = Path(tmpdir) / "images.yaml"
            images_yaml.write_text(
                sample_images_yaml(f"v0.5.7@{DIGEST_CCM}", f"v0.5.9@{DIGEST_MCM}", csi_entries=listed), encoding="utf-8"
            )
            res = self._run_bash(
                f'unset CSI_IMAGE_DIGESTS_FILE; update_extension_imagevector_csi "{images_yaml}"'
            )
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("not found", res.stderr)

    def test_ext_csi_imagevector_is_out_of_sync(self):
        pinned = {name: f"{tag}@{DIGEST_CSI}" for name, _, _, tag in CSI_IMAGES}

        def check_out_of_sync(listed_tags: dict[str, str] | None, tested_tags: dict[str, str] | None = None) -> bool:
            with tempfile.TemporaryDirectory() as tmpdir:
                images_yaml = Path(tmpdir) / "images.yaml"
                pipeline_config = Path(tmpdir) / "pipeline-configuration.yaml"
                csi_entries = "" if listed_tags is None else csi_images_yaml_entries(listed_tags)
                images_yaml.write_text(
                    sample_images_yaml(f"v0.5.7@{DIGEST_CCM}", f"v0.5.9@{DIGEST_MCM}", csi_entries=csi_entries),
                    encoding="utf-8",
                )
                pipeline_config.write_text(csi_pipeline_config(tested_tags), encoding="utf-8")
                res = self._run_bash(
                    f'if ext_csi_imagevector_is_out_of_sync "{images_yaml}" "{pipeline_config}"; then\n'
                    '  echo "out_of_sync"\nelse\n  echo "in_sync"\nfi\n'
                )
                self.assertEqual(res.returncode, 0, msg=res.stderr)
                return res.stdout.strip() == "out_of_sync"

        # Every CSI image pinned to the tested tag => in sync
        self.assertFalse(check_out_of_sync(pinned))
        # A tested tag that already carries a digest is compared by its version
        self.assertFalse(check_out_of_sync(pinned, {"csi-driver": f"v0.0.0-gke.45@{DIGEST_ALT}"}))
        # Tested tag but no digest => out of sync (forces the upgrade to a pinned tag)
        self.assertTrue(check_out_of_sync({**pinned, "csi-resizer": "v1.13.2-gdcag.7"}))
        # Malformed digest => out of sync
        self.assertTrue(check_out_of_sync({**pinned, "csi-resizer": "v1.13.2-gdcag.7@sha256:bad"}))
        # Pinned, but the pipeline now tests another tag => out of sync
        self.assertTrue(check_out_of_sync(pinned, {"csi-node-driver-registrar": "v2.13.0-gke.88"}))
        # CSI images the image vector does not list are not compared
        self.assertFalse(check_out_of_sync(None))

    def test_stage_scripts_wire_csi_digest_recording_and_pinning(self):
        build_text = BUILD_SCRIPT.read_text(encoding="utf-8")
        self.assertIn(
            'ext_csi_imagevector_is_out_of_sync "${EXT_DIR}/imagevector/images.yaml" "${PIPELINE_CONFIG_FILE}"', build_text
        )

        test_text = TEST_SCRIPT.read_text(encoding="utf-8")
        self.assertIn('"${REPO_ROOT}/integration/release/csiimages"', test_text)
        self.assertIn('--csi-image-digests-file="${CSI_IMAGE_DIGESTS_FILE}"', test_text)
        # The digests are recorded only after the functional suites have passed.
        self.assertLess(test_text.index("FAILED_SUITES[*]"), test_text.index("integration/release/csiimages"))

        publish_text = PUBLISH_SCRIPT.read_text(encoding="utf-8")
        self.assertIn(
            'update_extension_imagevector_csi "${bump_stage_dir}/imagevector/images.yaml" "${CSI_IMAGE_DIGESTS_FILE:-}"',
            publish_text,
        )
        self.assertIn(
            'update_extension_imagevector_csi "${ext_build_dir}/imagevector/images.yaml" "${CSI_IMAGE_DIGESTS_FILE:-}"',
            publish_text,
        )
        # The preflight check runs before the first image is promoted.
        self.assertLess(
            publish_text.index('resolve_csi_imagevector_tags "${TESTED_EXT_IMAGEVECTOR}"'),
            publish_text.index('retry_with_backoff docker pull "${src_image}"'),
        )

        constants_text = (REPO_ROOT / "scripts" / "release" / "helpers" / "constants.sh").read_text(encoding="utf-8")
        self.assertIn("export CSI_IMAGE_DIGESTS_FILE=", constants_text)

    def test_stage8_publish_script_wires_digest_resolution_and_validation(self):
        publish_text = PUBLISH_SCRIPT.read_text(encoding="utf-8")
        self.assertIn('read_imagevector_version "${prev_imagevector_file}" "machine-controller-manager-provider-gdch"', publish_text)
        self.assertIn('read_imagevector_version "${prev_imagevector_file}" "cloud-controller-manager"', publish_text)
        self.assertIn('resolve_image_digest "${PUBLIC_REGISTRY}/machine-controller-manager-provider-gdch:${MCM_PROVIDER_GDC_ARTIFACTS_VERSION}"', publish_text)
        self.assertIn('resolve_image_digest "${PUBLIC_REGISTRY}/cloud-controller-manager-gdch:${CLOUD_PROVIDER_GDC_ARTIFACTS_VERSION}"', publish_text)
        self.assertIn('validate_imagevector_for_release "${bump_stage_dir}/imagevector/images.yaml"', publish_text)
        self.assertIn('validate_imagevector_for_release "${ext_build_dir}/imagevector/images.yaml"', publish_text)

    @unittest.skipUnless(shutil.which("yq") and shutil.which("jq") and shutil.which("git"), "requires yq, jq, git")
    def test_stage8_tag_and_bump_pins_digests_and_blocks_latest(self):
        publish_text = PUBLISH_SCRIPT.read_text(encoding="utf-8")
        fn_block = publish_text.split("compute_next_dev_version() {", 1)[1].split(
            "\n# Run gosec SAST", 1
        )[0]
        fn_block = "compute_next_dev_version() {" + fn_block

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            bare_repo = root / "ext.git"
            seed_repo = root / "seed"
            bin_dir = root / "bin"
            bin_dir.mkdir()
            gh_calls_file = root / "gh-calls.jsonl"
            main_head_file = root / "main-head.txt"

            subprocess.check_call(["git", "init", "--bare", "-q", "-b", "main", str(bare_repo)])
            subprocess.check_call(["git", "clone", "-q", str(bare_repo), str(seed_repo)])
            for k, v in (
                ("user.name", "tester"),
                ("user.email", "tester@example.com"),
                ("commit.gpgsign", "false"),
                ("tag.gpgSign", "false"),
                ("tag.forceSignAnnotated", "false"),
            ):
                subprocess.check_call(["git", "-C", str(seed_repo), "config", k, v])

            (seed_repo / "imagevector").mkdir()
            (seed_repo / "VERSION").write_text("v0.5.7\n", encoding="utf-8")
            (seed_repo / "imagevector" / "images.yaml").write_text(
                sample_images_yaml(
                    f"v0.5.7@{DIGEST_CCM}", f"v0.5.8@{DIGEST_ALT}", csi_entries=csi_images_yaml_entries()
                ),
                encoding="utf-8",
            )
            csi_digests_file = root / "csi-image-digests.json"
            csi_digests_file.write_text(csi_image_digests(), encoding="utf-8")
            subprocess.check_call(["git", "-C", str(seed_repo), "add", "."])
            subprocess.check_call(["git", "-C", str(seed_repo), "commit", "-q", "-m", "release v0.5.7"])
            subprocess.check_call(["git", "-C", str(seed_repo), "tag", "v0.5.7"])
            (seed_repo / "VERSION").write_text("v0.5.8-dev\n", encoding="utf-8")
            subprocess.check_call(["git", "-C", str(seed_repo), "add", "VERSION"])
            subprocess.check_call(["git", "-C", str(seed_repo), "commit", "-q", "-m", "next version: v0.5.8-dev"])
            subprocess.check_call(["git", "-C", str(seed_repo), "push", "-q", "origin", "main", "--tags"])
            certified_sha = subprocess.check_output(
                ["git", "-C", str(seed_repo), "rev-parse", "HEAD"], text=True
            ).strip()
            main_head_file.write_text(certified_sha + "\n", encoding="utf-8")

            # Stub docker (resolves digests) and gh (records tag, release, GraphQL commit, and PR calls)
            make_executable(
                bin_dir / "docker",
                textwrap.dedent(
                    f"""\
                    #!/usr/bin/env bash
                    ref="${{@: -1}}"
                    case "$ref" in
                      *machine-controller-manager-provider-gdch:v0.5.9) printf '%s' "{DIGEST_MCM}" ;;
                      *cloud-controller-manager-gdch:v0.5.7) printf '%s' "{DIGEST_CCM}" ;;
                      *) echo "unexpected ref: $ref" >&2; exit 1 ;;
                    esac
                    """
                ),
            )
            make_executable(
                bin_dir / "gh",
                textwrap.dedent(
                    """\
                    #!/usr/bin/env python3
                    import json
                    import os
                    import sys

                    calls_file = os.environ["MOCK_GH_CALLS_FILE"]
                    main_head = open(os.environ["MOCK_GH_MAIN_HEAD_FILE"], encoding="utf-8").read().strip()
                    args = sys.argv[1:]
                    record = {"args": args}
                    if "--input" in args:
                        with open(args[args.index("--input") + 1], encoding="utf-8") as f:
                            record["input"] = json.load(f)
                    with open(calls_file, "a", encoding="utf-8") as f:
                        f.write(json.dumps(record) + "\\n")

                    if args[:3] == ["api", "-X", "POST"] and any("/git/refs" in a for a in args):
                        print(json.dumps({"ref": "created"}))
                        sys.exit(0)
                    if args[:1] == ["api"] and any("/git/ref/heads/" in a for a in args):
                        endpoint = next(a for a in args if "/git/ref/heads/" in a)
                        if endpoint.endswith("/git/ref/heads/main"):
                            print(main_head)
                            sys.exit(0)
                        sys.exit(1)
                    if args[:1] == ["api"] and any("/contents/" in a for a in args):
                        sys.exit(1)
                    if args[:2] == ["api", "graphql"]:
                        print(json.dumps({
                            "data": {
                                "createCommitOnBranch": {
                                    "commit": {
                                        "oid": "9999999999999999999999999999999999999999",
                                        "url": "https://github.com/gardener/gardener-extension-provider-gdc/commit/9999999",
                                        "signature": {"isValid": True},
                                    }
                                }
                            }
                        }))
                        sys.exit(0)
                    if args[:2] == ["release", "view"]:
                        sys.exit(1)
                    if args[:1] == ["api"] and any("/releases/tags/" in a for a in args):
                        sys.stderr.write("gh: Not Found (HTTP 404)\\n")
                        sys.exit(1)
                    if args[:1] == ["api"] and any("/releases?per_page=" in a for a in args):
                        print("[]")
                        sys.exit(0)
                    if args[:2] in (["release", "create"], ["release", "edit"]):
                        sys.exit(0)
                    if args[:2] == ["pr", "list"]:
                        sys.exit(0)
                    if args[:2] == ["pr", "create"]:
                        print("https://github.com/gardener/gardener-extension-provider-gdc/pull/99")
                        sys.exit(0)
                    sys.stderr.write(f"unexpected gh invocation: {args}\\n")
                    sys.exit(2)
                    """
                ),
            )

            notes_out = root / "release-notes.md"
            ci_common_sh = REPO_ROOT / "scripts" / "ci-common.sh"
            script_dir = PUBLISH_SCRIPT.parent
            env = {
                "GDC_RELEASE_GITHUB_TOKEN": "dummy-token",
                "PUBLIC_REGISTRY": "europe-docker.pkg.dev/gardener-project/releases/gardener/gardener-gdc-ci",
                "MCM_PROVIDER_GDC_ARTIFACTS_VERSION": "v0.5.9",
                "CLOUD_PROVIDER_GDC_ARTIFACTS_VERSION": "v0.5.7",
                "MCM_REPO": "https://github.com/gardener/machine-controller-manager-provider-gdc.git",
                "CCM_REPO": "https://github.com/GoogleCloudPlatform/cloud-provider-gdc.git",
                "SCRIPT_DIR": str(script_dir),
                "CSI_IMAGE_DIGESTS_FILE": str(csi_digests_file),
                "MOCK_GH_CALLS_FILE": str(gh_calls_file),
                "MOCK_GH_MAIN_HEAD_FILE": str(main_head_file),
                "RETRY_INITIAL_DELAY_SECONDS": "0",
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": f"url.file://{bare_repo}.insteadOf",
                "GIT_CONFIG_VALUE_0": "https://x-access-token:dummy-token@github.com/gardener/gardener-extension-provider-gdc.git",
            }
            res = self._run_bash(
                f'source "{ci_common_sh}"\n'
                f'source "{GITHUB_RELEASE_SH}"\n'
                + fn_block
                + f'\ntag_and_bump_gdc_repository "https://github.com/gardener/gardener-extension-provider-gdc.git" '
                + f'"main" "{certified_sha}" "v0.5.8" "bump-patch" "v0.5.7" "" "{notes_out}"\n',
                extra_env=env,
                prepend_path=bin_dir,
            )
            self.assertEqual(res.returncode, 0, msg=f"stdout:\n{res.stdout}\nstderr:\n{res.stderr}")

            # Protected main branch must not be mutated via direct git push.
            self.assertEqual(
                subprocess.check_output(["git", "-C", str(bare_repo), "rev-parse", "refs/heads/main"], text=True).strip(),
                certified_sha,
            )

            gh_calls = [json.loads(line) for line in gh_calls_file.read_text(encoding="utf-8").splitlines() if line.strip()]
            post_ref_calls = [c for c in gh_calls if c["args"][:3] == ["api", "-X", "POST"]]
            tag_calls = [c for c in post_ref_calls if "ref=refs/tags/v0.5.8" in c["args"]]
            self.assertEqual(len(tag_calls), 1)
            self.assertIn(f"sha={certified_sha}", tag_calls[0]["args"])

            gql_calls = [c for c in gh_calls if c["args"][:2] == ["api", "graphql"]]
            self.assertEqual(len(gql_calls), 1)
            gql_input = gql_calls[0]["input"]["variables"]["input"]
            self.assertEqual(gql_input["branch"]["branchName"], "chore/post-release-bump-v0.5.8")
            additions = {
                a["path"]: base64.b64decode(a["contents"]).decode("utf-8")
                for a in gql_input["fileChanges"]["additions"]
            }
            self.assertEqual(additions["VERSION"], "v0.5.9-dev\n")
            staged_iv = additions["imagevector/images.yaml"]
            self.assertIn(f"v0.5.9@{DIGEST_MCM}", staged_iv)
            self.assertIn(f"v0.5.7@{DIGEST_CCM}", staged_iv)
            for _, _, image, tag in CSI_IMAGES:
                self.assertRegex(
                    staged_iv,
                    rf"repository: {re.escape(CSI_LISTED_REGISTRY)}/{image}\n\s+tag: {re.escape(tag)}@{DIGEST_CSI}\n",
                )

            notes_text = notes_out.read_text(encoding="utf-8")
            self.assertIn("`machine-controller-manager-provider-gdch`: `v0.5.8` -> `v0.5.9`", notes_text)
            self.assertNotIn("`cloud-controller-manager`:", notes_text)

            # Record the v0.5.8 tag in bare_repo (as GitHub REST API would), then introduce a
            # forbidden `:latest` entry on main and verify fail-closed before tagging v0.5.9.
            subprocess.check_call(["git", "-C", str(bare_repo), "update-ref", "refs/tags/v0.5.8", certified_sha])
            subprocess.check_call(["git", "-C", str(seed_repo), "pull", "-q", "origin", "main", "--tags"])
            (seed_repo / "imagevector" / "images.yaml").write_text(
                sample_images_yaml(
                    f"v0.5.7@{DIGEST_CCM}",
                    f"v0.5.9@{DIGEST_MCM}",
                    extra_entries="- name: pause-container\n  repository: registry.example.com/pause\n  tag: latest\n",
                    csi_entries=csi_images_yaml_entries(),
                ),
                encoding="utf-8",
            )
            subprocess.check_call(["git", "-C", str(seed_repo), "add", "imagevector/images.yaml"])
            subprocess.check_call(["git", "-C", str(seed_repo), "commit", "-q", "-m", "add latest tag"])
            subprocess.check_call(["git", "-C", str(seed_repo), "push", "-q", "origin", "main"])
            latest_sha = subprocess.check_output(
                ["git", "-C", str(seed_repo), "rev-parse", "HEAD"], text=True
            ).strip()
            main_head_file.write_text(latest_sha + "\n", encoding="utf-8")
            gh_calls_file.write_text("", encoding="utf-8")

            res_fail = self._run_bash(
                f'source "{ci_common_sh}"\n'
                f'source "{GITHUB_RELEASE_SH}"\n'
                + fn_block
                + f'\ntag_and_bump_gdc_repository "https://github.com/gardener/gardener-extension-provider-gdc.git" '
                + f'"main" "{latest_sha}" "v0.5.9" "bump-patch" "v0.5.8" "" "{notes_out}"\n',
                extra_env=env,
                prepend_path=bin_dir,
            )
            self.assertNotEqual(res_fail.returncode, 0)
            self.assertIn("latest", res_fail.stderr.lower())
            fail_gh_calls = [
                json.loads(line) for line in gh_calls_file.read_text(encoding="utf-8").splitlines() if line.strip()
            ]
            self.assertEqual(fail_gh_calls, [])


if __name__ == "__main__":
    unittest.main()
