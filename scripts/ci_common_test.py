#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 Google LLC
#
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for retry_with_backoff and gdcloud_can_install_plugins in scripts/ci-common.sh."""

import os
import stat
import subprocess
import tempfile
import unittest


REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
CI_COMMON_SH = os.path.join(REPO_ROOT, "scripts", "ci-common.sh")


class CICommonRetryTest(unittest.TestCase):

    def _run_bash(self, script_body: str, extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env["RETRY_INITIAL_DELAY_SECONDS"] = "0"
        if extra_env:
            env.update(extra_env)
        full_script = f'set -euo pipefail\nsource "{CI_COMMON_SH}"\n{script_body}\n'
        return subprocess.run(
            ["bash", "-c", full_script],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )

    def test_succeeds_immediately_on_first_attempt(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            counter_file = os.path.join(tmpdir, "count")
            mock_cmd = os.path.join(tmpdir, "mock_cmd.sh")
            with open(mock_cmd, "w", encoding="utf-8") as f:
                f.write(
                    "#!/usr/bin/env bash\n"
                    f'count=$(cat "{counter_file}" 2>/dev/null || echo 0)\n'
                    f'echo $((count + 1)) > "{counter_file}"\n'
                    "exit 0\n"
                )
            os.chmod(mock_cmd, stat.S_IRWXU)

            res = self._run_bash(f'retry_with_backoff "{mock_cmd}" arg1')
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            with open(counter_file, encoding="utf-8") as f:
                self.assertEqual(int(f.read().strip()), 1)
            self.assertNotIn("::warning::", res.stderr)

    def test_retries_transient_ghcr_tag_not_found_and_succeeds(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            counter_file = os.path.join(tmpdir, "count")
            mock_helm = os.path.join(tmpdir, "mock_helm.sh")
            with open(mock_helm, "w", encoding="utf-8") as f:
                f.write(
                    "#!/usr/bin/env bash\n"
                    f'count=$(cat "{counter_file}" 2>/dev/null || echo 0)\n'
                    "next=$((count + 1))\n"
                    f'echo "${{next}}" > "{counter_file}"\n'
                    "if (( next < 3 )); then\n"
                    '  echo \'Error: failed to perform "Tag" on destination: sha256:9a553cc6: not found\' >&2\n'
                    "  exit 1\n"
                    "fi\n"
                    'echo "Pushed: ghcr.io/gardener/gardener-gdc-ci/private-cloud/gardenlet:1.154.1"\n'
                    "exit 0\n"
                )
            os.chmod(mock_helm, stat.S_IRWXU)

            res = self._run_bash(
                f'retry_with_backoff "{mock_helm}" push gardenlet-1.154.1.tgz oci://ghcr.io/gardener/gardener-gdc-ci/private-cloud',
                extra_env={"RETRY_MAX_ATTEMPTS": "4"},
            )
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            with open(counter_file, encoding="utf-8") as f:
                self.assertEqual(int(f.read().strip()), 3)
            self.assertIn("Attempt 1/4 failed", res.stderr)
            self.assertIn("Attempt 2/4 failed", res.stderr)
            self.assertIn("Pushed: ghcr.io/", res.stdout)

    def test_propagates_exit_code_after_exhausting_max_attempts(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            counter_file = os.path.join(tmpdir, "count")
            mock_fail = os.path.join(tmpdir, "mock_fail.sh")
            with open(mock_fail, "w", encoding="utf-8") as f:
                f.write(
                    "#!/usr/bin/env bash\n"
                    f'count=$(cat "{counter_file}" 2>/dev/null || echo 0)\n'
                    f'echo $((count + 1)) > "{counter_file}"\n'
                    "exit 42\n"
                )
            os.chmod(mock_fail, stat.S_IRWXU)

            res = self._run_bash(
                f'retry_with_backoff "{mock_fail}" push',
                extra_env={"RETRY_MAX_ATTEMPTS": "3"},
            )
            self.assertEqual(res.returncode, 42)
            with open(counter_file, encoding="utf-8") as f:
                self.assertEqual(int(f.read().strip()), 3)
            self.assertIn("::error::Command failed after 3 attempt(s) (exit 42)", res.stderr)

    def test_ci_common_does_not_use_world_writable_plugin_permissions(self):
        with open(CI_COMMON_SH, encoding="utf-8") as f:
            content = f.read()
        self.assertNotIn("chmod 0777", content)
        self.assertNotIn("--no-check-certificate", content)
        self.assertNotIn("(-k)", content)
        self.assertIn('--cacert "${ca_file}"', content)
        self.assertIn("--proto '=https' --proto-redir '=https'", content)

    def test_setup_gdc_credentials_verifies_tls_and_supports_bootstrap_ca(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            bin_dir = os.path.join(tmpdir, "bin")
            os.makedirs(bin_dir)
            args_log = os.path.join(tmpdir, "wget-args.txt")
            ca_copy = os.path.join(tmpdir, "bootstrap-ca-seen.pem")
            mock_wget = os.path.join(bin_dir, "wget")
            with open(mock_wget, "w", encoding="utf-8") as f:
                f.write(
                    "#!/usr/bin/env bash\n"
                    f'printf "%s\\n" "$@" > "{args_log}"\n'
                    'out=""\n'
                    'for arg in "$@"; do\n'
                    '  case "${arg}" in\n'
                    f'    --ca-certificate=*) cp "${{arg#--ca-certificate=}}" "{ca_copy}" ;;\n'
                    '  esac\n'
                    'done\n'
                    'while [[ $# -gt 0 ]]; do\n'
                    '  if [[ "$1" == "-O" ]]; then out="$2"; shift 2; else shift; fi\n'
                    'done\n'
                    'printf "FAKE-CA\\n" > "${out}"\n'
                )
            os.chmod(mock_wget, stat.S_IRWXU)

            sa_file = os.path.join(tmpdir, "sa.json")
            ca_file = os.path.join(tmpdir, "ca.crt")
            res = self._run_bash(
                f'setup_gdc_credentials "{sa_file}" "{ca_file}" "https://console.example.test" \'{{"name":"sa"}}\'',
                extra_env={
                    "PATH": f"{bin_dir}:{os.environ['PATH']}",
                    "GDC_BOOTSTRAP_CA_PEM": "-----BEGIN CERTIFICATE-----\nBOOT\n-----END CERTIFICATE-----",
                },
            )
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            with open(args_log, encoding="utf-8") as f:
                args = f.read()
            self.assertNotIn("--no-check-certificate", args)
            self.assertIn("--ca-certificate=", args)
            with open(ca_copy, encoding="utf-8") as f:
                self.assertIn("BOOT", f.read())

    def test_install_gdcloud_cli_fails_without_ca_bundle(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            sa_file = os.path.join(tmpdir, "sa.json")
            ca_file = os.path.join(tmpdir, "empty-ca.crt")
            with open(sa_file, "w", encoding="utf-8") as f:
                f.write('{"name":"sa"}')
            open(ca_file, "w", encoding="utf-8").close()

            # Strip directories containing gdcloud from PATH so install_gdcloud_cli
            # does not short-circuit on a developer machine with gdcloud installed.
            clean_path = os.pathsep.join(
                d for d in os.environ.get("PATH", "").split(os.pathsep)
                if d and not os.path.exists(os.path.join(d, "gdcloud"))
            )
            res = self._run_bash(
                f'install_gdcloud_cli "{sa_file}" "{ca_file}" "https://mgmt.example.test"',
                extra_env={"PATH": clean_path},
            )
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("missing or empty", res.stderr)


class CICommonGdcloudPluginsTest(unittest.TestCase):

    def _can_install_plugins(self, gdcloud_bin: str) -> bool:
        full_script = f'set -euo pipefail\nsource "{CI_COMMON_SH}"\ngdcloud_can_install_plugins "{gdcloud_bin}"\n'
        res = subprocess.run(["bash", "-c", full_script], capture_output=True, text=True, check=False)
        self.assertIn(res.returncode, (0, 1), msg=res.stderr)
        return res.returncode == 0

    def _make_binary(self, path: str) -> str:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write("#!/usr/bin/env bash\n")
        os.chmod(path, stat.S_IRWXU)
        return path

    def test_resolves_symlink_before_deriving_sdk_root(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            sdk_bin = self._make_binary(os.path.join(tmpdir, "sdk", "bin", "gdcloud"))
            os.makedirs(os.path.join(tmpdir, "sdk", "plugins"))
            link = os.path.join(tmpdir, "usr", "local", "bin", "gdcloud")
            os.makedirs(os.path.dirname(link))
            os.symlink(sdk_bin, link)

            self.assertTrue(self._can_install_plugins(link))
            # The directory next to the symlink's parent must be neither consulted nor created.
            self.assertFalse(os.path.exists(os.path.join(tmpdir, "usr", "local", "plugins")))

    def test_rejects_binary_outside_of_bin_directory_without_creating_plugins(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            gdcloud_bin = self._make_binary(os.path.join(tmpdir, "tools", "gdcloud"))

            self.assertFalse(self._can_install_plugins(gdcloud_bin))
            self.assertFalse(os.path.exists(os.path.join(tmpdir, "plugins")))
            self.assertFalse(os.path.exists(os.path.join(tmpdir, "tools", "plugins")))

    def test_accepts_writable_sdk_root_without_creating_plugins(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            gdcloud_bin = self._make_binary(os.path.join(tmpdir, "sdk", "bin", "gdcloud"))

            self.assertTrue(self._can_install_plugins(gdcloud_bin))
            self.assertFalse(os.path.exists(os.path.join(tmpdir, "sdk", "plugins")))

    @unittest.skipIf(os.geteuid() == 0, "root can write to read-only directories")
    def test_rejects_read_only_plugins_directory(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            gdcloud_bin = self._make_binary(os.path.join(tmpdir, "sdk", "bin", "gdcloud"))
            plugins_dir = os.path.join(tmpdir, "sdk", "plugins")
            os.makedirs(plugins_dir)
            os.chmod(plugins_dir, stat.S_IRUSR | stat.S_IXUSR)
            try:
                self.assertFalse(self._can_install_plugins(gdcloud_bin))
            finally:
                os.chmod(plugins_dir, stat.S_IRWXU)


class ReleaseConstantsTest(unittest.TestCase):

    def test_does_not_merge_ephemeral_docker_config_into_harbor_secret(self):
        constants_sh = os.path.join(
            os.path.dirname(os.path.abspath(__file__)),
            "release",
            "helpers",
            "constants.sh",
        )
        harbor_only = '{"auths":{"harbor.example.test":{"auth":"aGFyYm9y"}}}'
        ephemeral_ghcr = '{"auths":{"ghcr.io":{"auth":"ZXBoZW1lcmFs"}}}'
        with tempfile.TemporaryDirectory() as tmpdir:
            docker_dir = os.path.join(tmpdir, ".docker")
            os.makedirs(docker_dir)
            with open(os.path.join(docker_dir, "config.json"), "w", encoding="utf-8") as f:
                f.write(ephemeral_ghcr)
            env = os.environ.copy()
            env.update({
                "HOME": tmpdir,
                "RELEASE_WORK_DIR": os.path.join(tmpdir, "work"),
                "GDC_RELEASE_HARBOR_DOCKER_CONFIG_JSON": harbor_only,
            })
            res = subprocess.run(
                ["bash", "-c", f'set -euo pipefail; source "{constants_sh}"; printf "%s" "${{GDC_RELEASE_HARBOR_DOCKER_CONFIG_JSON}}"'],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            self.assertEqual(res.stdout, harbor_only)
            self.assertNotIn("ghcr.io", res.stdout)


if __name__ == "__main__":
    unittest.main()
