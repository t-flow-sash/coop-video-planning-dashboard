"""Descriptor-relative, ancestor-bound immutable file snapshots."""

from __future__ import annotations

import os
import stat
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

Identity = tuple[int, int, int, int, int, int]
RaceHook = Callable[[Path, str], None]


def identity(value: os.stat_result) -> Identity:
    return (
        value.st_dev,
        value.st_ino,
        value.st_mode,
        value.st_uid,
        value.st_gid,
        value.st_nlink,
    )


@dataclass(frozen=True)
class FileSnapshot:
    payload: bytes
    identity: Identity


@dataclass
class _Chain:
    fds: list[int]
    identities: tuple[Identity, ...]

    @property
    def parent_fd(self) -> int:
        return self.fds[-1]

    def close(self) -> None:
        for descriptor in reversed(self.fds):
            os.close(descriptor)


def _absolute_parts(path: Path) -> tuple[str, ...]:
    if not path.is_absolute():
        raise ValueError("secure_snapshot_path_not_absolute")
    parts = path.parts[1:]
    if not parts or any(part in {"", ".", ".."} for part in parts):
        raise ValueError("secure_snapshot_path_invalid")
    return parts


def _open_chain(directory: Path) -> _Chain:
    parts = _absolute_parts(directory)
    fds = [os.open("/", os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_DIRECTORY)]
    identities = [identity(os.fstat(fds[0]))]
    try:
        for part in parts:
            descriptor = os.open(
                part,
                os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_DIRECTORY,
                dir_fd=fds[-1],
            )
            metadata = os.fstat(descriptor)
            if not stat.S_ISDIR(metadata.st_mode) or metadata.st_nlink < 1:
                os.close(descriptor)
                raise PermissionError("secure_snapshot_directory_invalid")
            fds.append(descriptor)
            identities.append(identity(metadata))
        return _Chain(fds, tuple(identities))
    except BaseException:
        for descriptor in reversed(fds):
            os.close(descriptor)
        raise


def _assert_chain_current(directory: Path, expected: tuple[Identity, ...]) -> None:
    current = _open_chain(directory)
    try:
        if current.identities != expected:
            raise PermissionError("secure_snapshot_directory_rebound")
    finally:
        current.close()


def _read_member(
    chain: _Chain,
    path: Path,
    *,
    expected_uid: int,
    expected_gid: int,
    expected_mode: int,
    maximum: int,
    hook: RaceHook | None,
) -> FileSnapshot:
    descriptor = os.open(
        path.name,
        os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW,
        dir_fd=chain.parent_fd,
    )
    try:
        before = os.fstat(descriptor)
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_uid != expected_uid
            or before.st_gid != expected_gid
            or before.st_nlink != 1
            or stat.S_IMODE(before.st_mode) != expected_mode
            or not 1 <= before.st_size <= maximum
        ):
            raise PermissionError("secure_snapshot_file_invalid")
        chunks: list[bytes] = []
        total = 0
        while chunk := os.read(descriptor, 65536):
            total += len(chunk)
            if total > maximum:
                raise PermissionError("secure_snapshot_file_too_large")
            chunks.append(chunk)
        if hook is not None:
            hook(path, "after-read")
        after = os.fstat(descriptor)
        current = os.stat(path.name, dir_fd=chain.parent_fd, follow_symlinks=False)
        if (
            identity(before) != identity(after)
            or identity(after) != identity(current)
            or (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns)
        ):
            raise PermissionError("secure_snapshot_file_rebound")
        return FileSnapshot(b"".join(chunks), identity(after))
    finally:
        os.close(descriptor)


def secure_read(
    path: Path,
    *,
    expected_uid: int,
    expected_gid: int,
    expected_mode: int,
    maximum: int,
    hook: RaceHook | None = None,
) -> FileSnapshot:
    path = Path(path)
    _absolute_parts(path)
    chain = _open_chain(path.parent)
    try:
        result = _read_member(
            chain,
            path,
            expected_uid=expected_uid,
            expected_gid=expected_gid,
            expected_mode=expected_mode,
            maximum=maximum,
            hook=hook,
        )
        _assert_chain_current(path.parent, chain.identities)
        fresh = _open_chain(path.parent)
        try:
            current = os.stat(path.name, dir_fd=fresh.parent_fd, follow_symlinks=False)
            if identity(current) != result.identity:
                raise PermissionError("secure_snapshot_file_rebound")
        finally:
            fresh.close()
        return result
    finally:
        chain.close()


def secure_bundle(
    directory: Path,
    names: Iterable[str],
    *,
    expected_uid: int,
    expected_gid: int,
    expected_mode: int,
    maximum: int,
    directory_modes: set[int],
    hook: RaceHook | None = None,
) -> dict[str, bytes]:
    directory = Path(directory)
    chain = _open_chain(directory)
    try:
        metadata = os.fstat(chain.parent_fd)
        if (
            metadata.st_uid != expected_uid
            or metadata.st_gid != expected_gid
            or metadata.st_nlink < 1
            or stat.S_IMODE(metadata.st_mode) not in directory_modes
        ):
            raise PermissionError("secure_snapshot_bundle_invalid")
        result: dict[str, bytes] = {}
        for name in names:
            if Path(name).name != name or name in {"", ".", ".."}:
                raise ValueError("secure_snapshot_member_invalid")
            _assert_chain_current(directory, chain.identities)
            result[name] = _read_member(
                chain,
                directory / name,
                expected_uid=expected_uid,
                expected_gid=expected_gid,
                expected_mode=expected_mode,
                maximum=maximum,
                hook=hook,
            ).payload
        _assert_chain_current(directory, chain.identities)
        return result
    finally:
        chain.close()
