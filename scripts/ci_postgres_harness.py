"""Fail-closed CI PostgreSQL network and connection attestation."""

from __future__ import annotations

import argparse
import importlib
import ipaddress
import json
import os
import re
import socket
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, NamedTuple, Protocol, TextIO
from urllib.parse import urlsplit

HEX_64 = re.compile(r"^[0-9a-f]{64}$")
GITHUB_NETWORK = re.compile(r"^github_network_[0-9a-f]{32}$")
RUNNER_LABEL = re.compile(r"^[0-9a-f]{6}$")
SAFE_ALIAS = re.compile(r"^[a-z][a-z0-9-]{0,62}$")
SAFE_DATABASE = re.compile(r"^[a-z][a-z0-9_]*_test$")
SAFE_USER = re.compile(r"^[a-z][a-z0-9_]*$")


class AttestationError(RuntimeError):
    """The observed endpoint does not match the narrow CI contract."""


class DockerAttestation(NamedTuple):
    service_id: str
    host_port: int
    internal_port: int
    service_ip: str
    network_id: str
    network_name: str
    alias: str


class Resolver(Protocol):
    def __call__(
        self, host: str, port: int, *, type: socket.SocketKind
    ) -> Sequence[tuple[Any, ...]]: ...


class Connector(Protocol):
    def __call__(self, url: str, *, connect_timeout: int) -> Any: ...


def _require_hex_id(value: object, label: str) -> str:
    if not isinstance(value, str) or not HEX_64.fullmatch(value):
        raise AttestationError(f"{label} is not a full Docker id")
    return value


def _private_address(value: object, label: str) -> str:
    if not isinstance(value, str):
        raise AttestationError(f"{label} is missing")
    try:
        address = ipaddress.ip_address(value)
    except ValueError as exc:
        raise AttestationError(f"{label} is invalid") from exc
    if not address.is_private or address.is_loopback or address.is_unspecified:
        raise AttestationError(f"{label} must be private and non-loopback")
    return str(address)


def attest_docker_documents(
    service: Mapping[str, Any],
    network: Mapping[str, Any],
    *,
    expected_service_id: str,
    expected_host_port: int,
    expected_internal_port: int,
    expected_alias: str,
    expected_network_id: str | None = None,
    expected_network_name: str | None = None,
    expected_service_ip: str | None = None,
    require_prior_attestation: bool = False,
) -> DockerAttestation:
    """Validate one Actions service and its single job-scoped bridge network."""
    service_id = _require_hex_id(service.get("Id"), "service id")
    if service_id != _require_hex_id(expected_service_id, "expected service id"):
        raise AttestationError("service id does not match the Actions service")
    if type(expected_host_port) is not int or not 1024 <= expected_host_port <= 65535:
        raise AttestationError("expected host port is invalid")
    if (
        type(expected_internal_port) is not int
        or not 1 <= expected_internal_port <= 65535
    ):
        raise AttestationError("expected internal port is invalid")
    if not SAFE_ALIAS.fullmatch(expected_alias):
        raise AttestationError("expected network alias is invalid")

    if require_prior_attestation and not all(
        (expected_network_id, expected_network_name, expected_service_ip)
    ):
        raise AttestationError("prior network attestation is incomplete")

    state = service.get("State")
    if not isinstance(state, Mapping) or state.get("Status") != "running":
        raise AttestationError("PostgreSQL service is not running")
    health = state.get("Health")
    if not isinstance(health, Mapping) or health.get("Status") != "healthy":
        raise AttestationError("PostgreSQL service is not healthy")

    settings = service.get("NetworkSettings")
    if not isinstance(settings, Mapping):
        raise AttestationError("service network settings are missing")
    ports = settings.get("Ports")
    if not isinstance(ports, Mapping):
        raise AttestationError("service port bindings are missing")
    port_key = f"{expected_internal_port}/tcp"
    expected_binding = [{"HostIp": "127.0.0.1", "HostPort": str(expected_host_port)}]
    if ports.get(port_key) != expected_binding:
        raise AttestationError("PostgreSQL host binding is not exact")
    foreign_bindings = {
        key: value for key, value in ports.items() if key != port_key and value
    }
    if foreign_bindings:
        raise AttestationError("PostgreSQL service has an additional host binding")

    service_networks = settings.get("Networks")
    if not isinstance(service_networks, Mapping) or len(service_networks) != 1:
        raise AttestationError("service must have exactly one container network")
    network_name, endpoint = next(iter(service_networks.items()))
    if not isinstance(network_name, str) or not GITHUB_NETWORK.fullmatch(network_name):
        raise AttestationError("service is not on a job-scoped GitHub Actions network")
    if not isinstance(endpoint, Mapping):
        raise AttestationError("service network endpoint is missing")
    network_id = _require_hex_id(endpoint.get("NetworkID"), "network id")
    service_ip = _private_address(endpoint.get("IPAddress"), "service address")
    aliases = endpoint.get("Aliases")
    if not isinstance(aliases, list) or aliases.count(expected_alias) != 1:
        raise AttestationError(
            "expected PostgreSQL network alias is missing or duplicated"
        )
    extra_aliases = [alias for alias in aliases if alias != expected_alias]
    if any(
        not isinstance(alias, str)
        or len(alias) < 12
        or not service_id.startswith(alias)
        for alias in extra_aliases
    ):
        raise AttestationError("service has a foreign network alias")

    if expected_network_id is not None and network_id != expected_network_id:
        raise AttestationError("network id differs from prior attestation")
    if expected_network_name is not None and network_name != expected_network_name:
        raise AttestationError("network name differs from prior attestation")
    if expected_service_ip is not None and service_ip != expected_service_ip:
        raise AttestationError("service address differs from prior attestation")

    if network.get("Id") != network_id or network.get("Name") != network_name:
        raise AttestationError("network document does not match the service route")
    if network.get("Driver") != "bridge":
        raise AttestationError("Actions network is not an isolated bridge")
    labels = network.get("Labels")
    if (
        not isinstance(labels, Mapping)
        or len(labels) != 1
        or not all(
            isinstance(key, str) and RUNNER_LABEL.fullmatch(key) and value == ""
            for key, value in labels.items()
        )
    ):
        raise AttestationError("Actions network runner label is not exact")
    containers = network.get("Containers")
    if not isinstance(containers, Mapping) or set(containers) != {service_id}:
        raise AttestationError("Actions network contains a foreign container")
    member = containers[service_id]
    service_name = service.get("Name")
    if not isinstance(member, Mapping) or not isinstance(service_name, str):
        raise AttestationError("network membership document is incomplete")
    if member.get("Name") != service_name.removeprefix("/"):
        raise AttestationError("network member name does not match the service")
    member_address = member.get("IPv4Address")
    if not isinstance(member_address, str):
        raise AttestationError("network member address is missing")
    try:
        member_ip = str(ipaddress.ip_interface(member_address).ip)
    except ValueError as exc:
        raise AttestationError("network member address is invalid") from exc
    if member_ip != service_ip:
        raise AttestationError("network member address does not match the service")

    return DockerAttestation(
        service_id,
        expected_host_port,
        expected_internal_port,
        service_ip,
        network_id,
        network_name,
        expected_alias,
    )


def _required(environment: Mapping[str, str], name: str) -> str:
    value = environment.get(name)
    if not value:
        raise AttestationError(f"{name} attestation is missing")
    return value


def verify_database_connection(
    environment: Mapping[str, str],
    *,
    resolver: Resolver = socket.getaddrinfo,
    connector: Connector | None = None,
) -> None:
    """Resolve and query the DB from inside the production image before mutation."""
    database_url = _required(environment, "DATABASE_URL")
    expected_alias = _required(environment, "CI_POSTGRES_NETWORK_ALIAS")
    expected_ip = _private_address(
        _required(environment, "CI_POSTGRES_SERVICE_IP"),
        "CI_POSTGRES_SERVICE_IP",
    )
    expected_port_text = _required(environment, "CI_POSTGRES_INTERNAL_PORT")
    expected_database = _required(environment, "CI_POSTGRES_DATABASE")
    expected_user = _required(environment, "CI_POSTGRES_USER")
    if not expected_port_text.isascii() or not expected_port_text.isdecimal():
        raise AttestationError("CI_POSTGRES_INTERNAL_PORT is invalid")
    expected_port = int(expected_port_text)
    if not 1 <= expected_port <= 65535:
        raise AttestationError("CI_POSTGRES_INTERNAL_PORT is invalid")
    if not SAFE_ALIAS.fullmatch(expected_alias):
        raise AttestationError("CI_POSTGRES_NETWORK_ALIAS is invalid")
    if not SAFE_DATABASE.fullmatch(expected_database):
        raise AttestationError("CI_POSTGRES_DATABASE is not an isolated test database")
    if not SAFE_USER.fullmatch(expected_user):
        raise AttestationError("CI_POSTGRES_USER is invalid")

    parsed = urlsplit(database_url)
    if (
        parsed.scheme != "postgresql+psycopg"
        or parsed.hostname != expected_alias
        or parsed.port != expected_port
        or parsed.path != f"/{expected_database}"
        or parsed.username != expected_user
        or parsed.password is None
        or parsed.query
        or parsed.fragment
    ):
        raise AttestationError(
            "container database URL does not match the attested route"
        )

    answers = resolver(expected_alias, expected_port, type=socket.SOCK_STREAM)
    resolved = {
        str(ipaddress.ip_address(answer[4][0]))
        for answer in answers
        if len(answer) >= 5 and isinstance(answer[4], tuple) and answer[4]
    }
    if resolved != {expected_ip}:
        raise AttestationError("resolved service address does not match attestation")

    if connector is None:
        psycopg = importlib.import_module("psycopg")
        connector = psycopg.connect
    psycopg_url = "postgresql" + database_url.removeprefix("postgresql+psycopg")
    with connector(psycopg_url, connect_timeout=3) as connection:
        row = connection.execute(
            "SELECT current_database(), current_user, session_user, "
            "inet_server_addr()::text, inet_server_port()"
        ).fetchone()
    expected_row = (
        expected_database,
        expected_user,
        expected_user,
        expected_ip,
        expected_port,
    )
    if row != expected_row:
        raise AttestationError("database identity read-back does not match attestation")


def _docker_json(arguments: list[str]) -> Mapping[str, Any]:
    process = subprocess.run(
        ["docker", *arguments],
        check=True,
        capture_output=True,
        text=True,
        timeout=10,
    )
    document = json.loads(process.stdout)
    if not isinstance(document, list) or len(document) != 1:
        raise AttestationError("Docker inspect returned an unexpected document")
    item = document[0]
    if not isinstance(item, Mapping):
        raise AttestationError("Docker inspect item is not an object")
    return item


def _write_github_env(path: Path, result: DockerAttestation) -> None:
    values = {
        "TEST_DATABASE_EXPECTED_CLIENT_PORT": str(result.host_port),
        "TEST_DATABASE_EXPECTED_SERVER_ADDRESS": result.service_ip,
        "TEST_DATABASE_EXPECTED_SERVER_PORT": str(result.internal_port),
        "CI_POSTGRES_NETWORK_ID": result.network_id,
        "CI_POSTGRES_NETWORK_NAME": result.network_name,
        "CI_POSTGRES_NETWORK_ALIAS": result.alias,
        "CI_POSTGRES_SERVICE_IP": result.service_ip,
        "CI_POSTGRES_INTERNAL_PORT": str(result.internal_port),
    }
    with path.open("a", encoding="utf-8") as target:
        for key, value in values.items():
            target.write(f"{key}={value}\n")


def _attest_docker(arguments: argparse.Namespace) -> None:
    service = _docker_json(["inspect", arguments.service_id])
    settings = service.get("NetworkSettings")
    if not isinstance(settings, Mapping):
        raise AttestationError("service network settings are missing")
    networks = settings.get("Networks")
    if not isinstance(networks, Mapping) or len(networks) != 1:
        raise AttestationError("service must have exactly one container network")
    endpoint = next(iter(networks.values()))
    if not isinstance(endpoint, Mapping):
        raise AttestationError("service network endpoint is missing")
    network_id = _require_hex_id(endpoint.get("NetworkID"), "network id")
    network = _docker_json(["network", "inspect", network_id])
    result = attest_docker_documents(
        service,
        network,
        expected_service_id=arguments.service_id,
        expected_host_port=arguments.host_port,
        expected_internal_port=arguments.internal_port,
        expected_alias=arguments.alias,
        expected_network_id=arguments.expected_network_id,
        expected_network_name=arguments.expected_network_name,
        expected_service_ip=arguments.expected_service_ip,
        require_prior_attestation=arguments.require_prior_attestation,
    )
    if arguments.github_env is not None:
        _write_github_env(arguments.github_env, result)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command", required=True)
    docker_parser = subparsers.add_parser("attest-docker")
    docker_parser.add_argument("--service-id", required=True)
    docker_parser.add_argument("--host-port", required=True, type=int)
    docker_parser.add_argument("--internal-port", required=True, type=int)
    docker_parser.add_argument("--alias", required=True)
    docker_parser.add_argument("--expected-network-id")
    docker_parser.add_argument("--expected-network-name")
    docker_parser.add_argument("--expected-service-ip")
    docker_parser.add_argument("--require-prior-attestation", action="store_true")
    docker_parser.add_argument("--github-env", type=Path)
    subparsers.add_parser("verify-connection")
    return parser


def main(argv: Sequence[str] | None = None, *, stderr: TextIO = sys.stderr) -> int:
    arguments = _parser().parse_args(argv)
    try:
        if arguments.command == "attest-docker":
            _attest_docker(arguments)
        else:
            verify_database_connection(os.environ)
    except (
        AttestationError,
        OSError,
        subprocess.SubprocessError,
        json.JSONDecodeError,
    ) as exc:
        print(f"ci-postgres-attestation: {exc}", file=stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
