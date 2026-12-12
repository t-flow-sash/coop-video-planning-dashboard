from __future__ import annotations

import importlib.util
import socket
import unittest
from pathlib import Path
from typing import Any, Self

MODULE_PATH = Path(__file__).resolve().parents[1] / "ci_postgres_harness.py"
SPEC = importlib.util.spec_from_file_location("ci_postgres_harness", MODULE_PATH)
if SPEC is None or SPEC.loader is None:
    raise RuntimeError(f"cannot load {MODULE_PATH}")
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)
AttestationError = MODULE.AttestationError
attest_docker_documents = MODULE.attest_docker_documents
verify_database_connection = MODULE.verify_database_connection


SERVICE_ID = "a" * 64
NETWORK_ID = "b" * 64
SERVICE_IP = "172.19.0.2"
HOST_PORT = 32817
INTERNAL_PORT = 55437
NETWORK_NAME = "github_network_" + "c" * 32


def service_document() -> dict[str, Any]:
    return {
        "Id": SERVICE_ID,
        "Name": "/postgres-service",
        "State": {"Status": "running", "Health": {"Status": "healthy"}},
        "NetworkSettings": {
            "Ports": {
                "55437/tcp": [{"HostIp": "127.0.0.1", "HostPort": str(HOST_PORT)}]
            },
            "Networks": {
                NETWORK_NAME: {
                    "NetworkID": NETWORK_ID,
                    "IPAddress": SERVICE_IP,
                    "Aliases": ["postgres", SERVICE_ID[:12]],
                }
            },
        },
    }


def network_document() -> dict[str, Any]:
    return {
        "Id": NETWORK_ID,
        "Name": NETWORK_NAME,
        "Driver": "bridge",
        "Labels": {"d4e5f6": ""},
        "Containers": {
            SERVICE_ID: {
                "Name": "postgres-service",
                "IPv4Address": f"{SERVICE_IP}/16",
            }
        },
    }


class DockerNetworkAttestationTests(unittest.TestCase):
    def test_accepts_dynamic_loopback_host_port_and_internal_container_port(
        self,
    ) -> None:
        result = attest_docker_documents(
            service_document(),
            network_document(),
            expected_service_id=SERVICE_ID,
            expected_host_port=HOST_PORT,
            expected_internal_port=INTERNAL_PORT,
            expected_alias="postgres",
        )

        self.assertEqual(result.host_port, HOST_PORT)
        self.assertEqual(result.internal_port, INTERNAL_PORT)
        self.assertEqual(result.network_id, NETWORK_ID)
        self.assertEqual(result.service_ip, SERVICE_IP)

    def test_rejects_wrong_dynamic_host_port(self) -> None:
        with self.assertRaisesRegex(AttestationError, "host binding"):
            attest_docker_documents(
                service_document(),
                network_document(),
                expected_service_id=SERVICE_ID,
                expected_host_port=HOST_PORT + 1,
                expected_internal_port=INTERNAL_PORT,
                expected_alias="postgres",
            )

    def test_rejects_foreign_network_route(self) -> None:
        with self.assertRaisesRegex(AttestationError, "network id"):
            attest_docker_documents(
                service_document(),
                network_document(),
                expected_service_id=SERVICE_ID,
                expected_host_port=HOST_PORT,
                expected_internal_port=INTERNAL_PORT,
                expected_alias="postgres",
                expected_network_id="d" * 64,
            )

    def test_rejects_foreign_network_name(self) -> None:
        service = service_document()
        network = network_document()
        foreign_name = "shared-production"
        service["NetworkSettings"]["Networks"] = {
            foreign_name: service["NetworkSettings"]["Networks"].pop(NETWORK_NAME)
        }
        network["Name"] = foreign_name

        with self.assertRaisesRegex(AttestationError, "GitHub Actions network"):
            attest_docker_documents(
                service,
                network,
                expected_service_id=SERVICE_ID,
                expected_host_port=HOST_PORT,
                expected_internal_port=INTERNAL_PORT,
                expected_alias="postgres",
            )

    def test_rejects_foreign_or_missing_alias(self) -> None:
        service = service_document()
        service["NetworkSettings"]["Networks"][NETWORK_NAME]["Aliases"] = [
            "foreign-postgres"
        ]

        with self.assertRaisesRegex(AttestationError, "alias"):
            attest_docker_documents(
                service,
                network_document(),
                expected_service_id=SERVICE_ID,
                expected_host_port=HOST_PORT,
                expected_internal_port=INTERNAL_PORT,
                expected_alias="postgres",
            )

    def test_recheck_requires_prior_network_attestation(self) -> None:
        with self.assertRaisesRegex(AttestationError, "prior network attestation"):
            attest_docker_documents(
                service_document(),
                network_document(),
                expected_service_id=SERVICE_ID,
                expected_host_port=HOST_PORT,
                expected_internal_port=INTERNAL_PORT,
                expected_alias="postgres",
                require_prior_attestation=True,
            )


class ContainerDatabaseIdentityTests(unittest.TestCase):
    def environment(self) -> dict[str, str]:
        return {
            "DATABASE_URL": (
                "postgresql+psycopg://coop:coop@postgres:55437/"
                "coop_image_migration_test"
            ),
            "CI_POSTGRES_NETWORK_ALIAS": "postgres",
            "CI_POSTGRES_SERVICE_IP": SERVICE_IP,
            "CI_POSTGRES_INTERNAL_PORT": str(INTERNAL_PORT),
            "CI_POSTGRES_DATABASE": "coop_image_migration_test",
            "CI_POSTGRES_USER": "coop",
        }

    @staticmethod
    def resolver(*_args: object, **_kwargs: object) -> list[tuple[Any, ...]]:
        return [
            (
                socket.AF_INET,
                socket.SOCK_STREAM,
                socket.IPPROTO_TCP,
                "",
                (SERVICE_IP, INTERNAL_PORT),
            )
        ]

    def test_rejects_alias_resolving_to_foreign_listener(self) -> None:
        def foreign_resolver(
            *_args: object, **_kwargs: object
        ) -> list[tuple[Any, ...]]:
            return [
                (
                    socket.AF_INET,
                    socket.SOCK_STREAM,
                    socket.IPPROTO_TCP,
                    "",
                    ("172.19.0.9", INTERNAL_PORT),
                )
            ]

        with self.assertRaisesRegex(AttestationError, "resolved service address"):
            verify_database_connection(
                self.environment(),
                resolver=foreign_resolver,
                connector=lambda *_a, **_k: None,
            )

    def test_connection_failure_is_fail_closed(self) -> None:
        def refused(*_args: object, **_kwargs: object) -> object:
            raise ConnectionRefusedError("connection refused")

        with self.assertRaises(ConnectionRefusedError):
            verify_database_connection(
                self.environment(), resolver=self.resolver, connector=refused
            )

    def test_missing_container_route_attestation_is_rejected(self) -> None:
        environment = self.environment()
        del environment["CI_POSTGRES_SERVICE_IP"]

        with self.assertRaisesRegex(AttestationError, "CI_POSTGRES_SERVICE_IP"):
            verify_database_connection(
                environment, resolver=self.resolver, connector=lambda *_a, **_k: None
            )

    def test_accepts_exact_database_user_and_server_read_back(self) -> None:
        expected_row = (
            "coop_image_migration_test",
            "coop",
            "coop",
            SERVICE_IP,
            INTERNAL_PORT,
        )

        class Cursor:
            def fetchone(self) -> tuple[object, ...]:
                return expected_row

        class Connection:
            def __enter__(self) -> Self:
                return self

            def __exit__(self, *_args: object) -> None:
                return None

            def execute(self, _query: str) -> Cursor:
                return Cursor()

        verify_database_connection(
            self.environment(),
            resolver=self.resolver,
            connector=lambda *_args, **_kwargs: Connection(),
        )

    def test_rejects_wrong_database_identity_read_back(self) -> None:
        class Cursor:
            def fetchone(self) -> tuple[object, ...]:
                return (
                    "coop_image_migration_test",
                    "coop",
                    "coop",
                    "172.19.0.9",
                    INTERNAL_PORT,
                )

        class Connection:
            def __enter__(self) -> Self:
                return self

            def __exit__(self, *_args: object) -> None:
                return None

            def execute(self, _query: str) -> Cursor:
                return Cursor()

        with self.assertRaisesRegex(AttestationError, "identity read-back"):
            verify_database_connection(
                self.environment(),
                resolver=self.resolver,
                connector=lambda *_args, **_kwargs: Connection(),
            )


if __name__ == "__main__":
    unittest.main()
