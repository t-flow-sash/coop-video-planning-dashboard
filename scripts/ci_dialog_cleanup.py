from __future__ import annotations

import argparse
import os
import stat
import sys

EXIT_REFUSED = 78
PREFIX = "dialog-private-bundle."


def refuse(message: str) -> None:
    print(f"refusing dialog cleanup: {message}", file=sys.stderr)
    raise SystemExit(EXIT_REFUSED)


def checked_metadata(
    directory_fd: int,
    name: str,
    *,
    expected_device: int,
    expected_uid: int,
) -> os.stat_result:
    value = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
    if value.st_dev != expected_device or value.st_uid != expected_uid:
        refuse("tree identity mismatch")
    return value


def verify_tree(directory_fd: int, *, expected_device: int, expected_uid: int) -> None:
    for name in os.listdir(directory_fd):
        value = checked_metadata(
            directory_fd,
            name,
            expected_device=expected_device,
            expected_uid=expected_uid,
        )
        if not stat.S_ISDIR(value.st_mode):
            continue
        child_fd = os.open(
            name,
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
            dir_fd=directory_fd,
        )
        try:
            opened = os.fstat(child_fd)
            if (opened.st_dev, opened.st_ino, opened.st_uid) != (
                value.st_dev,
                value.st_ino,
                value.st_uid,
            ):
                refuse("directory changed during verification")
            verify_tree(
                child_fd,
                expected_device=expected_device,
                expected_uid=expected_uid,
            )
        finally:
            os.close(child_fd)


def remove_tree(directory_fd: int, *, expected_device: int, expected_uid: int) -> None:
    os.fchmod(directory_fd, 0o700)
    for name in os.listdir(directory_fd):
        value = checked_metadata(
            directory_fd,
            name,
            expected_device=expected_device,
            expected_uid=expected_uid,
        )
        if stat.S_ISDIR(value.st_mode):
            child_fd = os.open(
                name,
                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                dir_fd=directory_fd,
            )
            try:
                opened = os.fstat(child_fd)
                if (opened.st_dev, opened.st_ino, opened.st_uid) != (
                    value.st_dev,
                    value.st_ino,
                    value.st_uid,
                ):
                    refuse("directory changed during removal")
                remove_tree(
                    child_fd,
                    expected_device=expected_device,
                    expected_uid=expected_uid,
                )
            finally:
                os.close(child_fd)
            os.rmdir(name, dir_fd=directory_fd)
        else:
            os.unlink(name, dir_fd=directory_fd)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--runner-temp", required=True)
    parser.add_argument("--target", required=True)
    parser.add_argument("--device", required=True, type=int)
    parser.add_argument("--inode", required=True, type=int)
    parser.add_argument("--uid", required=True, type=int)
    args = parser.parse_args()

    runner_temp = os.path.abspath(args.runner_temp)
    target = os.path.abspath(args.target)
    name = os.path.basename(target)
    if (
        not os.path.isabs(args.runner_temp)
        or not os.path.isabs(args.target)
        or os.path.dirname(target) != runner_temp
        or not name.startswith(PREFIX)
        or name in {PREFIX, ".", ".."}
        or args.uid != os.geteuid()
    ):
        refuse("path scope mismatch")

    runner_fd = os.open(
        runner_temp,
        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
    )
    try:
        runner_metadata = os.fstat(runner_fd)
        if runner_metadata.st_uid != args.uid:
            refuse("runner temp ownership mismatch")
        target_metadata = checked_metadata(
            runner_fd,
            name,
            expected_device=args.device,
            expected_uid=args.uid,
        )
        if (
            not stat.S_ISDIR(target_metadata.st_mode)
            or target_metadata.st_ino != args.inode
        ):
            refuse("target identity mismatch")
        target_fd = os.open(
            name,
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
            dir_fd=runner_fd,
        )
        try:
            opened = os.fstat(target_fd)
            if (opened.st_dev, opened.st_ino, opened.st_uid) != (
                args.device,
                args.inode,
                args.uid,
            ):
                refuse("target changed during open")
            verify_tree(
                target_fd,
                expected_device=args.device,
                expected_uid=args.uid,
            )
            remove_tree(
                target_fd,
                expected_device=args.device,
                expected_uid=args.uid,
            )
        finally:
            os.close(target_fd)
        os.rmdir(name, dir_fd=runner_fd)
    except (OSError, ValueError) as error:
        refuse(str(error))
    finally:
        os.close(runner_fd)


if __name__ == "__main__":
    main()
