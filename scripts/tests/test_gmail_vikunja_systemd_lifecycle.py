"""End-to-end lifecycle tests for the host-local Gmail-Vikunja oneshot.

The tests execute the real ``run`` and ``install`` bytes from the repository.
Only ``docker``, ``git`` targets and the installation root are substituted, so
no real Docker daemon, PostgreSQL or systemd is required.
"""

from __future__ import annotations

import fcntl
import hashlib
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DEPLOY = ROOT / "infrastructure" / "gmail-vikunja-systemd"
SHA = "1" * 40
IMAGE_ID = "sha256:" + "2" * 64
RUNTIME_KEYS = {
    "DATABASE_URL": "postgresql+psycopg://gmail_vikunja_writer:secret-placeholder@192.0.2.10:5432/coop",
    "VIKUNJA_URL": "https://192.0.2.11:443",
    "VIKUNJA_URL_SHA256": "a" * 64,
    "VIKUNJA_TOKEN": "secret-placeholder-token",
    "VIKUNJA_BOT_USER_ID": "2",
    "VIKUNJA_BOT_USERNAME_SHA256": "b" * 64,
    "VIKUNJA_PROJECT_ID": "3",
    "VIKUNJA_VIEW_ID": "16",
    "VIKUNJA_DEFAULT_BUCKET_ID": "17",
    "VIKUNJA_REVIEW_LABEL_ID": "1",
    "VIKUNJA_INSTANCE_KEY": "zionhermes-vikunja",
    "GMAIL_VIKUNJA_SOURCE_ID": "11111111-1111-1111-1111-111111111111",
}
LIBEXEC_FILES = (
    "install-egress-firewall",
    "install",
    "quarantine",
    "rollback",
    "run",
    "uninstall",
    "update-release-manifest",
    "validate-activation",
    "validate-network-bindings",
    "validate-runtime-env",
    "verify",
    "verify-units",
)
DOCKER_STUB = r"""#!/usr/bin/env bash
set -u
log="${STUB_DOCKER_LOG:?}"
printf 'docker %s\n' "$*" >>"$log"
cmd="${1:-}"
shift || true
case "$cmd" in
  image)
    sub="${1:-}"
    shift || true
    [[ "$sub" == inspect ]] || exit 1
    if printf '%s' "$*" | grep -q 'Config.Labels'; then
      printf '%s\n' "${STUB_SOURCE_REVISION:?}"
    else
      printf '%s\n' "${STUB_IMAGE_ID:?}"
    fi
    ;;
  network)
    exit 0
    ;;
  run)
    if printf '%s\n' "$@" | grep -qx '/app/image-source-revision'; then
      printf '%s\n' "${STUB_SOURCE_REVISION:?}"
      exit 0
    fi
    cidfile=''
    cid_next=false
    for arg in "$@"; do
      if [[ "$cid_next" == true ]]; then cidfile="$arg"; cid_next=false; fi
      [[ "$arg" == "--cidfile" ]] && cid_next=true
    done
    printf 'WORKER_ARGV:%s\n' "$*" >>"$log"
    printf 'stub-container-id\n' >"${cidfile:-/dev/null}"
    exit "${STUB_WORKER_EXIT:-0}"
    ;;
  container)
    exit "${STUB_PRESENT_EXIT:-1}"
    ;;
  rm)
    exit "${STUB_RM_EXIT:-1}"
    ;;
  *)
    exit 1
    ;;
esac
"""


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class LifecycleBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        stub = self.bin / "docker"
        stub.write_text(DOCKER_STUB)
        stub.chmod(0o755)
        self.log = self.tmp / "docker.log"
        self.log.write_text("")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def environment(self, **extra: str) -> dict[str, str]:
        env = {
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "HOME": str(self.tmp),
            "STUB_DOCKER_LOG": str(self.log),
            "STUB_IMAGE_ID": IMAGE_ID,
            "STUB_SOURCE_REVISION": SHA,
        }
        env.update(extra)
        return env

    def bundle(self, root: Path) -> Path:
        libexec = root / "usr" / "local" / "libexec" / "coop-gmail-vikunja"
        libexec.mkdir(parents=True)
        for name in LIBEXEC_FILES:
            target = libexec / name
            shutil.copy2(DEPLOY / name, target)
            assert sha256(target) == sha256(DEPLOY / name), name
            target.chmod(0o755)
        return libexec

    def state(self, root: Path, credential: bool = False) -> Path:
        directory = root / "etc" / "coop-gmail-vikunja"
        directory.mkdir(parents=True)
        mode = 0o400 if credential else 0o600
        for name, content in (
            ("runtime.env", "".join(f"{k}={v}\n" for k, v in RUNTIME_KEYS.items())),
            (
                "network.env",
                "DB_IP=192.0.2.10\nDB_PORT=5432\nVIKUNJA_IP=192.0.2.11\nVIKUNJA_PORT=443\n",
            ),
            ("image.env", f"IMAGE_ID={IMAGE_ID}\nSOURCE_REVISION={SHA}\n"),
            (
                "activation",
                f"GMAIL_VIKUNJA_ARMED=true\nKILL_SWITCH=false\nAPPROVED_SHA={SHA}\n",
            ),
            ("armed", "armed\n"),
        ):
            path = directory / name
            path.write_text(content)
            path.chmod(mode)
        return directory


class RunLifecycleTests(LifecycleBase):
    def run_shadow(
        self, root: Path, *args: str, **extra: str
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                str(root / "usr/local/libexec/coop-gmail-vikunja/run"),
                *(args or ("shadow",)),
            ],
            env=self.environment(COOP_GMAIL_VIKUNJA_ROOT=str(root), **extra),
            capture_output=True,
            text=True,
            check=False,
        )

    def test_success_exit_zero_despite_docker_rm_failure(self) -> None:
        root = self.tmp / "root"
        self.bundle(root)
        self.state(root)
        result = self.run_shadow(root, STUB_WORKER_EXIT="0", STUB_RM_EXIT="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        log = self.log.read_text()
        self.assertIn("--env-file", log)
        self.assertIn("WORKER_ARGV:", log)

    def test_worker_failure_status_is_preserved(self) -> None:
        root = self.tmp / "root"
        self.bundle(root)
        self.state(root)
        result = self.run_shadow(root, STUB_WORKER_EXIT="2", STUB_RM_EXIT="1")
        # Exit 2 is the worker's own failure status; a failing cleanup must not
        # rewrite it to 1.
        self.assertEqual(result.returncode, 2, result.stderr)
        result = self.run_shadow(
            root, STUB_WORKER_EXIT="7", STUB_PRESENT_EXIT="0", STUB_RM_EXIT="1"
        )
        self.assertEqual(result.returncode, 7, result.stderr)
        self.assertIn("container cleanup failed", result.stderr)

    def test_existing_container_is_removed_once(self) -> None:
        root = self.tmp / "root"
        self.bundle(root)
        self.state(root)
        result = self.run_shadow(
            root, STUB_WORKER_EXIT="0", STUB_PRESENT_EXIT="0", STUB_RM_EXIT="0"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("docker rm -f stub-container-id", self.log.read_text())

    def test_lock_contention_exits_three(self) -> None:
        root = self.tmp / "root"
        self.bundle(root)
        self.state(root)
        runtime = root / "run" / "coop-gmail-vikunja"
        runtime.mkdir(parents=True, exist_ok=True)
        lock_path = runtime / "run.lock"
        with lock_path.open("a+", encoding="utf-8") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                result = self.run_shadow(root)
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertNotIn("WORKER_ARGV:", self.log.read_text())

    def test_credential_directory_is_validated_by_the_service_user(self) -> None:
        root = self.tmp / "root"
        self.bundle(root)
        credential = self.tmp / "credentials"
        credential.mkdir()
        for name, content in (
            (
                "runtime.env",
                "".join(f"{k}={v}\n" for k, v in RUNTIME_KEYS.items()),
            ),
            (
                "network.env",
                "DB_IP=192.0.2.10\nDB_PORT=5432\nVIKUNJA_IP=192.0.2.11\nVIKUNJA_PORT=443\n",
            ),
            ("image.env", f"IMAGE_ID={IMAGE_ID}\nSOURCE_REVISION={SHA}\n"),
            (
                "activation",
                f"GMAIL_VIKUNJA_ARMED=true\nKILL_SWITCH=false\nAPPROVED_SHA={SHA}\n",
            ),
            ("armed", "armed\n"),
        ):
            path = credential / name
            path.write_text(content)
            path.chmod(0o400)
        result = self.run_shadow(root, "shadow", CREDENTIALS_DIRECTORY=str(credential))
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_live_without_activation_is_refused(self) -> None:
        root = self.tmp / "root"
        self.bundle(root)
        self.state(root)
        (root / "etc/coop-gmail-vikunja/armed").unlink()
        result = self.run_shadow(root, "live")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertNotIn("WORKER_ARGV:", self.log.read_text())

    def test_loopback_target_is_refused_at_run_time(self) -> None:
        root = self.tmp / "root"
        self.bundle(root)
        state = self.state(root)
        (state / "network.env").write_text(
            "DB_IP=127.0.0.1\nDB_PORT=5432\nVIKUNJA_IP=192.0.2.11\nVIKUNJA_PORT=443\n"
        )
        (state / "network.env").chmod(0o600)
        runtime_env = state / "runtime.env"
        # Rewrite the DB host in the runtime URL so only the binding validator
        # can catch the loopback target.
        runtime_env.write_text(
            runtime_env.read_text().replace("192.0.2.10", "127.0.0.1")
        )
        runtime_env.chmod(0o600)
        result = self.run_shadow(root)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertNotIn("WORKER_ARGV:", self.log.read_text())

    def test_secrets_never_reach_docker_argv(self) -> None:
        root = self.tmp / "root"
        self.bundle(root)
        self.state(root)
        result = self.run_shadow(root)
        self.assertEqual(result.returncode, 0, result.stderr)
        log = self.log.read_text()
        for secret in ("DATABASE_URL=", "VIKUNJA_TOKEN=", "secret-placeholder"):
            self.assertNotIn(secret, log)
        self.assertIn("--env-file", log)
        self.assertIn("GMAIL_VIKUNJA_MODE=shadow", log)


class InstallLifecycleTests(LifecycleBase):
    def make_bundle(self) -> tuple[Path, str]:
        bundle = self.tmp / "bundle"
        bundle.mkdir()
        for item in DEPLOY.iterdir():
            if item.is_file():
                shutil.copy2(item, bundle / item.name)
        subprocess.run(
            [str(bundle / "update-release-manifest")], check=True, capture_output=True
        )
        git = [
            "git",
            "-C",
            str(bundle),
            "-c",
            "user.name=ci",
            "-c",
            "user.email=ci@example.invalid",
        ]
        subprocess.run([*git, "init", "--quiet"], check=True, capture_output=True)
        subprocess.run([*git, "add", "-A"], check=True, capture_output=True)
        subprocess.run(
            [*git, "commit", "--quiet", "-m", "bundle"], check=True, capture_output=True
        )
        revision = subprocess.run(
            ["git", "-C", str(bundle), "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        return bundle, revision

    def runtime_env(self) -> Path:
        env_file = self.tmp / "runtime.env"
        env_file.write_text("".join(f"{k}={v}\n" for k, v in RUNTIME_KEYS.items()))
        env_file.chmod(0o600)
        return env_file

    def install(
        self, bundle: Path, root: Path, revision: str, *extra: str
    ) -> subprocess.CompletedProcess[str]:
        root.mkdir(exist_ok=True)
        return subprocess.run(
            [
                str(bundle / "install"),
                "--root",
                str(root),
                "--image-id",
                IMAGE_ID,
                "--source-revision",
                revision,
                "--runtime-env",
                str(self.runtime_env()),
                "--db-ip",
                "192.0.2.10",
                "--db-port",
                "5432",
                "--vikunja-ip",
                "192.0.2.11",
                "--vikunja-port",
                "443",
                *extra,
            ],
            env=self.environment(STUB_SOURCE_REVISION=revision),
            capture_output=True,
            text=True,
            check=False,
        )

    def test_install_attests_staged_and_installed_bytes(self) -> None:
        bundle, revision = self.make_bundle()
        root = self.tmp / "root"
        result = self.install(bundle, root, revision)
        self.assertEqual(result.returncode, 0, result.stderr)
        manifest = {}
        for line in (bundle / "expected-release.sha256").read_text().splitlines():
            digest, name = line.split(maxsplit=1)
            manifest[name.strip()] = digest
        updater_digest, updater_name = (
            (bundle / "expected-release-updater.sha256").read_text().split(maxsplit=1)
        )
        manifest[updater_name.strip()] = updater_digest
        libexec = root / "usr/local/libexec/coop-gmail-vikunja"
        for name in (
            "run",
            "rollback",
            "validate-network-bindings",
            "verify",
            "install",
            "verify-units",
            "update-release-manifest",
        ):
            self.assertEqual(sha256(libexec / name), manifest[name], name)
            self.assertEqual((libexec / name).stat().st_mode & 0o777, 0o755)
        doc = root / "usr/local/share/doc/coop-gmail-vikunja/README.md"
        self.assertEqual(sha256(doc), manifest["README.md"])
        units = root / "etc/systemd/system"
        for name in (
            "coop-gmail-vikunja.service",
            "coop-gmail-vikunja.timer",
            "coop-gmail-vikunja-firewall.service",
        ):
            self.assertEqual(sha256(units / name), manifest[name], name)
        state = root / "etc/coop-gmail-vikunja"
        self.assertEqual(
            (state / "image.env").read_text(),
            f"IMAGE_ID={IMAGE_ID}\nSOURCE_REVISION={revision}\n",
        )
        self.assertEqual(
            (state / "activation").read_text(),
            f"GMAIL_VIKUNJA_ARMED=false\nKILL_SWITCH=true\nAPPROVED_SHA={revision}\n",
        )
        self.assertEqual(
            (state / "network.env").read_text(),
            "DB_IP=192.0.2.10\nDB_PORT=5432\nVIKUNJA_IP=192.0.2.11\nVIKUNJA_PORT=443\n",
        )
        self.assertEqual(
            (state / "restore-quarantine").read_text(), "restore-quarantine\n"
        )
        self.assertFalse((state / "armed").exists())
        for name in (
            "runtime.env",
            "image.env",
            "activation",
            "network.env",
            "restore-quarantine",
        ):
            self.assertEqual((state / name).stat().st_mode & 0o777, 0o600, name)

    def test_install_keeps_proxy_pin_on_its_own_line(self) -> None:
        bundle, revision = self.make_bundle()
        root = self.tmp / "pinned-root"
        root.mkdir()
        runtime = self.tmp / "pinned-runtime.env"
        values = dict(RUNTIME_KEYS)
        values["DATABASE_URL"] = "postgresql+psycopg://user:secret@172.18.0.2:5432/coop"
        values["VIKUNJA_URL"] = "http://127.0.0.1:3456"
        runtime.write_text("".join(f"{key}={value}\n" for key, value in values.items()))
        runtime.chmod(0o600)
        result = subprocess.run(
            [
                str(bundle / "install"),
                "--root",
                str(root),
                "--image-id",
                IMAGE_ID,
                "--source-revision",
                revision,
                "--runtime-env",
                str(runtime),
                "--db-ip",
                "172.18.0.2",
                "--db-port",
                "5432",
                "--vikunja-ip",
                "127.0.0.1",
                "--vikunja-port",
                "3456",
                "--vikunja-proxy-unit",
                "vikunja-loopback-proxy.service",
            ],
            env=self.environment(STUB_SOURCE_REVISION=revision),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            (root / "etc/coop-gmail-vikunja/network.env").read_text(),
            "DB_IP=172.18.0.2\nDB_PORT=5432\nVIKUNJA_IP=127.0.0.1\n"
            "VIKUNJA_PORT=3456\nVIKUNJA_PROXY_UNIT=vikunja-loopback-proxy.service\n",
        )

    def test_install_refuses_wrong_revision_and_dirty_tree(self) -> None:
        bundle, revision = self.make_bundle()
        root = self.tmp / "root"
        wrong = self.install(bundle, root, "3" * 40)
        self.assertEqual(wrong.returncode, 2, wrong.stderr)
        self.assertIn("does not match --source-revision", wrong.stderr)
        self.assertFalse((root / "usr/local/libexec/coop-gmail-vikunja/run").exists())

        (bundle / "README.md").write_text("tampered\n")
        dirty = self.install(bundle, root, revision)
        self.assertEqual(dirty.returncode, 2, dirty.stderr)
        self.assertIn("dirty", dirty.stderr)
        self.assertFalse((root / "usr/local/libexec/coop-gmail-vikunja/run").exists())

    def test_install_fails_closed_when_target_cannot_be_attested(self) -> None:
        bundle, revision = self.make_bundle()
        root = self.tmp / "root"
        libexec = root / "usr/local/libexec/coop-gmail-vikunja"
        libexec.mkdir(parents=True)
        (libexec / "run").mkdir()
        result = self.install(bundle, root, revision)
        self.assertNotEqual(result.returncode, 0, result.stderr)
        # State is written only after both attestations pass.
        self.assertFalse((root / "etc/coop-gmail-vikunja/activation").exists())

    def test_install_requires_explicit_export_ack_without_git(self) -> None:
        bundle, revision = self.make_bundle()
        shutil.rmtree(bundle / ".git")
        root = self.tmp / "root"
        refused = self.install(bundle, root, revision)
        self.assertEqual(refused.returncode, 2, refused.stderr)
        self.assertIn("COOP_GMAIL_VIKUNJA_EXPORT", refused.stderr)
        accepted = subprocess.run(
            [
                str(bundle / "install"),
                "--root",
                str(root),
                "--image-id",
                IMAGE_ID,
                "--source-revision",
                revision,
                "--runtime-env",
                str(self.runtime_env()),
                "--db-ip",
                "192.0.2.10",
                "--db-port",
                "5432",
                "--vikunja-ip",
                "192.0.2.11",
                "--vikunja-port",
                "443",
            ],
            env=self.environment(
                STUB_SOURCE_REVISION=revision, COOP_GMAIL_VIKUNJA_EXPORT="1"
            ),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(accepted.returncode, 0, accepted.stderr)


class RollbackLifecycleTests(LifecycleBase):
    def copy_bundle(self) -> Path:
        bundle = self.tmp / "bundle"
        bundle.mkdir()
        for item in DEPLOY.iterdir():
            if item.is_file():
                shutil.copy2(item, bundle / item.name)
        return bundle

    def test_rollback_refuses_tampered_bundle_before_install(self) -> None:
        bundle = self.copy_bundle()
        (bundle / "run").write_text("#!/bin/sh\nexit 0\n")
        result = subprocess.run(
            [
                str(bundle / "rollback"),
                str(bundle),
                "--image-id",
                IMAGE_ID,
                "--source-revision",
                SHA,
            ],
            env=self.environment(COOP_GMAIL_VIKUNJA_ROOT=str(self.tmp / "root")),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("failed hash attestation", result.stderr)

    def test_rollback_requires_explicit_pins(self) -> None:
        bundle = self.copy_bundle()
        result = subprocess.run(
            [str(bundle / "rollback"), str(bundle)],
            env=self.environment(COOP_GMAIL_VIKUNJA_ROOT=str(self.tmp / "root")),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("image pin and source revision", result.stderr)


if __name__ == "__main__":
    unittest.main()
