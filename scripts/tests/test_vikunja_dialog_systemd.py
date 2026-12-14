from __future__ import annotations

import ast
import hashlib
import importlib.machinery
import importlib.util
import json
import os
import pwd
import re
import sqlite3
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).parents[2]
UNIT = (
    ROOT / "infrastructure" / "vikunja-dialog-systemd" / "coop-vikunja-dialog.service"
)
INSTALL = ROOT / "infrastructure" / "vikunja-dialog-systemd" / "install"
BASE = ROOT / "infrastructure" / "vikunja-dialog-systemd"


def _helper_capabilities() -> dict[str, dict[str, object]]:
    value = json.loads((BASE / "helper-capabilities.json").read_text())
    assert value["schema"] == 2
    assert (
        value["claim"]
        == "source-derived mutation primitive coverage; not behavioral completeness"
    )
    return value["helpers"]


def _discovered_mutator_capabilities(source: str) -> set[str]:
    capabilities: set[str] = set()
    evidence_actions = (
        "ensure",
        "replace",
        "replace-stdin",
        "remove",
        "publish-stdin",
        "remove-digest",
        "remove-json",
        "remove-text",
    )
    for action in evidence_actions:
        if f'"$evidence" {action} ' in source:
            capabilities.add(f"evidence:{action}")
    scans = {
        "filesystem:create": ("O_CREAT", "os.mkdir(", ".mkdir(", "install -d "),
        "filesystem:replace": ("os.replace(", "os.rename(", "renameat2(", "mv -"),
        "filesystem:remove": (
            "os.unlink(",
            "shutil.rmtree(",
            "rm -",
            "rmdir ",
            "unlink()",
        ),
        "filesystem:metadata": (
            "os.chmod(",
            ".chmod(",
            "os.fchmod(",
            "os.chown(",
            "os.fchown(",
            "chmod ",
            "chown ",
            "install -m ",
            "install -d ",
        ),
        "sqlite:write": (
            "sqlite3.connect(temporary",
            "sqlite3.connect(sys.argv[2])",
            "sqlite3.connect(target",
            'run" migrate',
            'coop-vikunja-dialog/run" register-activation',
        ),
        "systemctl:mutate": (" enable --now ", " disable --now ", " stop "),
    }
    for capability, patterns in scans.items():
        if any(pattern in source for pattern in patterns):
            capabilities.add(capability)
    redirections = (
        line
        for line in source.splitlines()
        if ">" in line and "/dev/null" not in line and ">&2" not in line
    )
    if any(
        re.search(r"(?:^|[^0-9])>{1,2}\s*\"?\$|exec\s+[0-9]+>", line)
        for line in redirections
    ):
        capabilities.add("shell:redirection")
    return capabilities


def test_helper_capabilities_are_complete_and_every_mutator_holds_global_lock() -> None:
    capabilities = _helper_capabilities()
    installed = {
        line.split("coop-vikunja-dialog/", 1)[1]
        for line in (BASE / "expected-release.sha256").read_text().splitlines()
        if "usr/local/libexec/coop-vikunja-dialog/" in line
    }
    bundle_control_plane = {"install-bundle", "release-tree", "gate"}
    assert set(capabilities) == installed | bundle_control_plane
    for name, declaration in sorted(capabilities.items()):
        source_name = "root-dialog-probe-gate" if name == "gate" else name
        source = (BASE / source_name).read_text()
        discovered = _discovered_mutator_capabilities(source)
        assert set(declaration["mutates"]) == discovered, name
        lock_policy = declaration["lock"]
        if discovered:
            if lock_policy == "acquire-assert":
                assert "lifecycle-lock" in source, name
                assert " acquire " in source and " assert " in source, name
            elif lock_policy == "assert":
                assert "require_mutation_lock" in source, name
            elif lock_policy == "inherited":
                assert "DIALOG_LIFECYCLE_LOCK_FD" in source, name
            elif lock_policy == "bootstrap-exception":
                assert declaration["scope"] in {
                    "lifecycle-lock-bootstrap",
                    "runtime-control-plane-bootstrap",
                    "root-probe-control-plane",
                }
                assert declaration["exception"]
            else:
                pytest.fail(f"{name}: mutator has no lock capability")
        else:
            assert lock_policy == "none", name


def test_mutating_shell_helpers_separate_prefix_from_canonical_lock_root() -> None:
    declarations = _helper_capabilities()
    for name, declaration in sorted(declarations.items()):
        if not declaration["mutates"] or declaration["lock"] != "acquire-assert":
            continue
        source = (BASE / name).read_text()
        assert "DIALOG_INSTALL_ROOT" in source, name
        assert "DIALOG_LIFECYCLE_LOCK_ROOT" in source, name
        assert '"$lock" acquire "$lock_root"' in source, name
        assert '"$lock" assert "$lock_root"' in source, name
    migrate = (BASE / "migrate-state").read_text()
    assert 'case "$root" in (/) root=;; esac' in migrate
    assert (
        'export DIALOG_INSTALL_ROOT="$root" DIALOG_LIFECYCLE_LOCK_ROOT="$lock_root"'
        in migrate
    )
    assert "DIALOG_PRODUCTION_PREFIX_ADAPTER" in migrate


@pytest.mark.parametrize(
    ("loser", "arguments"),
    (
        ("rollback-state", ()),
        ("register-activation-generation", ("a" * 40, "b" * 40, "1", "approval")),
        ("install-bundle", ("a" * 40, "b" * 40)),
    ),
)
def test_concurrent_migration_lifecycle_loser_is_75_and_tree_unchanged(
    tmp_path: Path, loser: str, arguments: tuple[str, ...]
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    _prepare_isolated_root_marker(root)
    installed_helpers = root / "usr/local/libexec/coop-vikunja-dialog"
    installed_helpers.mkdir(parents=True)
    (installed_helpers / "lifecycle-lock").write_bytes(
        (BASE / "lifecycle-lock").read_bytes()
    )
    (installed_helpers / "lifecycle-lock").chmod(0o555)
    before = _tree_mode_hash_snapshot(root, isolated_root=True)
    command = """
set -eu
lock=$1; root=$2; loser=$3; shift 3
"$lock" acquire "$root" /bin/sh -c 'touch "$1/held"; sleep 1' sh "$root" & holder=$!
while [ ! -f "$root/held" ]; do sleep 0.01; done
set +e
"$loser" "$root" "$@" >"$root/loser.out" 2>"$root/loser.err"
rc=$?
set -e
wait "$holder"
rm -f "$root/held" "$root/loser.out" "$root/loser.err"
printf '%s\n' "$rc"
"""
    completed = _run_isolated_root(
        root,
        "/bin/sh",
        "-c",
        command,
        "sh",
        BASE / "lifecycle-lock",
        root,
        BASE / loser,
        *arguments,
        text=True,
        capture_output=True,
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout == "75\n"
    assert _tree_mode_hash_snapshot(root, isolated_root=True) == before


@pytest.mark.parametrize(
    ("loser", "arguments"),
    (
        ("rollback-state", ()),
        ("register-activation-generation", ("a" * 40, "b" * 40, "1", "approval")),
        ("install-bundle", ("a" * 40, "b" * 40)),
    ),
)
def test_real_migrate_winner_blocks_loser_before_database_or_receipt_mutation(
    tmp_path: Path, loser: str, arguments: tuple[str, ...]
) -> None:
    root = tmp_path / "root"
    helpers = root / "usr/local/libexec/coop-vikunja-dialog"
    base = root / "etc/coop-vikunja-dialog"
    state_dir = root / "var/lib/coop-vikunja-dialog"
    helpers.mkdir(parents=True)
    base.mkdir(parents=True)
    state_dir.mkdir(parents=True)
    _prepare_isolated_root_marker(root)
    for name in ("migrate-state", "evidence-file", "lifecycle-lock"):
        (helpers / name).write_bytes((BASE / name).read_bytes())
        (helpers / name).chmod(0o555)
    (base / "source-sha").write_text("a" * 40 + "\n")
    (base / "source-sha").chmod(0o444)
    state = state_dir / "bridge.db"
    with sqlite3.connect(state) as database:
        database.execute("CREATE TABLE preserved(value TEXT NOT NULL)")
        database.execute("INSERT INTO preserved VALUES ('before-loser')")
        database.execute("PRAGMA user_version=4")
    (helpers / "quarantine").write_text(
        '#!/bin/sh\nif [ "${1:-}" = set ]; then touch "$DIALOG_INSTALL_ROOT/winner-held"; '
        'while [ ! -e "$DIALOG_INSTALL_ROOT/winner-release" ]; do sleep 0.01; done; fi\n'
    )
    (helpers / "verify-quarantine").write_text("#!/bin/sh\nexit 0\n")
    (helpers / "run").write_text(
        "#!/bin/sh\n/usr/bin/python3 -I -B - \"$DIALOG_STATE_DB\" <<'PY'\n"
        "import sqlite3,sys\nwith sqlite3.connect(sys.argv[1]) as db: db.execute('PRAGMA user_version=9')\n"
        'PY\nprintf \'{"ceremony_id":"ceremony-real-migrate-winner","command":"migrate","outcome":"ok"}\\n\'\n'
    )
    for name in ("quarantine", "verify-quarantine", "run"):
        (helpers / name).chmod(0o555)
    command = """
set -eu
root=$1; migrate=$2; loser=$3; shift 3
"$migrate" "$root" >"$root/winner.out" 2>"$root/winner.err" & winner=$!
while [ ! -e "$root/winner-held" ]; do sleep 0.01; done
before=$(sha256sum "$root/var/lib/coop-vikunja-dialog/bridge.db"; test ! -e "$root/etc/coop-vikunja-dialog/migration-receipt.json")
set +e
"$loser" "$root" "$@" >"$root/loser.out" 2>"$root/loser.err"
loser_rc=$?
set -e
after=$(sha256sum "$root/var/lib/coop-vikunja-dialog/bridge.db"; test ! -e "$root/etc/coop-vikunja-dialog/migration-receipt.json")
test "$before" = "$after"
touch "$root/winner-release"
wait "$winner"
printf '%s\n' "$loser_rc"
"""
    completed = _run_isolated_root(
        root,
        "/bin/sh",
        "-c",
        command,
        "sh",
        root,
        helpers / "migrate-state",
        BASE / loser,
        *arguments,
        text=True,
        capture_output=True,
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout == "75\n"
    assert (base / "migration-receipt.json").is_file()
    with sqlite3.connect(f"file:{state}?mode=ro", uri=True) as database:
        assert database.execute("PRAGMA user_version").fetchone() == (9,)
        assert database.execute("SELECT value FROM preserved").fetchone() == (
            "before-loser",
        )


def test_production_prefix_adapter_runs_argumentless_migration_with_root_lock(
    tmp_path: Path,
) -> None:
    root = tmp_path / "root"
    production_receipt = Path("/etc/coop-vikunja-dialog/migration-receipt.json")
    if os.path.lexists(production_receipt):
        production_metadata = production_receipt.lstat()
        production_snapshot: object = (
            production_metadata.st_dev,
            production_metadata.st_ino,
            production_metadata.st_mode,
            production_metadata.st_size,
            production_metadata.st_mtime_ns,
            production_metadata.st_ctime_ns,
        )
    else:
        production_snapshot = None
    helpers = root / "usr/local/libexec/coop-vikunja-dialog"
    base = root / "etc/coop-vikunja-dialog"
    helpers.mkdir(parents=True)
    base.mkdir(parents=True)
    _prepare_isolated_root_marker(root)
    for name in ("migrate-state", "evidence-file", "lifecycle-lock", "quarantine"):
        (helpers / name).write_bytes((BASE / name).read_bytes())
        (helpers / name).chmod(0o555)
    (helpers / "verify-quarantine").write_text("#!/bin/sh\nexit 0\n")
    (helpers / "run").write_text(
        "#!/bin/sh\nprintf '%s\\n' "
        '\'{"ceremony_id":"ceremony-production-prefix","command":"migrate","outcome":"ok"}\'\n'
    )
    (helpers / "verify-quarantine").chmod(0o555)
    (helpers / "run").chmod(0o555)
    (base / "source-sha").write_text("a" * 40 + "\n")
    (base / "source-sha").chmod(0o444)
    completed = _run_isolated_root(
        root,
        helpers / "migrate-state",
        text=True,
        capture_output=True,
        env={
            "PATH": "/usr/bin:/bin",
            "DIALOG_INSTALL_ROOT": "",
            "DIALOG_LIFECYCLE_LOCK_ROOT": "/",
            "DIALOG_PRODUCTION_PREFIX_ADAPTER": str(root),
        },
    )
    assert completed.returncode == 0, completed.stderr
    receipt = json.loads((base / "migration-receipt.json").read_text())
    assert receipt["ceremony_id"] == "ceremony-production-prefix"
    assert (root / "var/lib/coop-vikunja-dialog/lifecycle.lock").is_file()
    if os.path.lexists(production_receipt):
        production_metadata = production_receipt.lstat()
        current_production_snapshot: object = (
            production_metadata.st_dev,
            production_metadata.st_ino,
            production_metadata.st_mode,
            production_metadata.st_size,
            production_metadata.st_mtime_ns,
            production_metadata.st_ctime_ns,
        )
    else:
        current_production_snapshot = None
    assert current_production_snapshot == production_snapshot


def test_global_lifecycle_lock_is_nonblocking_and_nested_safe(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    lock = BASE / "lifecycle-lock"
    completed = _run_isolated_root(
        root,
        lock,
        "acquire",
        root,
        "/bin/sh",
        "-c",
        '"$1" assert "$2" && env -u DIALOG_LIFECYCLE_LOCK_FD '
        '"$1" acquire "$2" /usr/bin/touch "$3"',
        "sh",
        lock,
        root,
        root / "mutated",
        text=True,
        capture_output=True,
    )
    assert completed.returncode == 75
    assert completed.stderr == "dialog lifecycle busy\n"
    assert not (root / "mutated").exists()


def test_lifecycle_lock_bootstraps_fresh_isolated_install_root(tmp_path: Path) -> None:
    root = tmp_path / "install-root"
    lock = BASE / "lifecycle-lock"
    result = _run_isolated_root(
        root,
        lock,
        "acquire",
        root,
        "/bin/true",
        prepare=False,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    metadata = root.lstat()
    assert stat.S_ISDIR(metadata.st_mode)
    assert stat.S_IMODE(metadata.st_mode) == 0o700


def test_lifecycle_lock_raw_unprivileged_bootstrap_fails_root_contract(
    tmp_path: Path,
) -> None:
    root = tmp_path / "install-root"
    result = _run_unprivileged_negative(
        BASE / "lifecycle-lock",
        "acquire",
        root,
        "/bin/true",
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode != 0


def test_lifecycle_lock_bootstrap_rejects_noncanonical_or_unsafe_root(
    tmp_path: Path,
) -> None:
    lock = BASE / "lifecycle-lock"
    target = tmp_path / "target"
    target.mkdir()
    symlink = tmp_path / "install-root"
    symlink.symlink_to(target, target_is_directory=True)
    for root in (symlink, tmp_path / "wrong-name"):
        result = subprocess.run(
            [str(lock), "acquire", str(root), "/bin/true"],
            text=True,
            capture_output=True,
            check=False,
        )
        assert result.returncode != 0
    symlink.unlink()
    symlink.mkdir(mode=0o777)
    symlink.chmod(0o777)
    result = subprocess.run(
        [str(lock), "acquire", str(symlink), "/bin/true"],
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode != 0


def test_lifecycle_evidence_helpers_have_no_raw_safety_removal() -> None:
    for name in (
        "activation-smoke",
        "arm",
        "enable-timer",
        "register-activation-generation",
        "quarantine",
        "rollback",
    ):
        source = (BASE / name).read_text()
        assert 'rm -f -- "$base/' not in source, name
        assert 'rm -f "$base/' not in source, name


def test_evidence_contract_includes_all_fixed_lifecycle_markers() -> None:
    loader = importlib.machinery.SourceFileLoader(
        "dialog_evidence", str(BASE / "evidence-file")
    )
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    assert module.PAYLOADS == {
        "pending": b"pending\n",
        "armed": b"armed\n",
        "quarantine": b"quarantined\n",
        "tombstone": b"rollback-invalidated-v1\n",
    }


def test_evidence_mutations_require_same_root_inherited_lock(tmp_path: Path) -> None:
    root = tmp_path / "root"
    base = root / "etc/coop-vikunja-dialog"
    helpers = root / "usr/local/libexec/coop-vikunja-dialog"
    base.mkdir(parents=True)
    helpers.mkdir(parents=True)
    for name in ("evidence-file", "lifecycle-lock"):
        (helpers / name).write_bytes((BASE / name).read_bytes())
        (helpers / name).chmod(0o555)
    raw = _run_isolated_root(
        root,
        helpers / "evidence-file",
        "ensure",
        base,
        "armed",
        "armed",
        text=True,
        capture_output=True,
    )
    assert raw.returncode != 0
    assert not (base / "armed").exists()
    locked = _run_isolated_root(
        root,
        helpers / "lifecycle-lock",
        "acquire",
        root,
        helpers / "evidence-file",
        "ensure",
        base,
        "armed",
        "armed",
        text=True,
        capture_output=True,
    )
    assert locked.returncode == 0, locked.stderr
    assert (base / "armed").read_bytes() == b"armed\n"


def _fakeroot_state(root: Path) -> Path:
    return root.parent / f".{root.name}.isolated-root.fakeroot"


def _root_contract_command(root: Path, *command: object) -> list[str]:
    values = [str(value) for value in command]
    if os.geteuid() == 0:
        return values
    state = _fakeroot_state(root)
    arguments = ["fakeroot"]
    if state.exists():
        arguments.extend(("-i", str(state)))
    return [*arguments, "-s", str(state), "--", *values]


def _assert_root_evidence(root: Path, path: Path) -> None:
    completed = subprocess.run(
        _root_contract_command(root, "stat", "-c", "%u:%g:%a:%h", path),
        check=True,
        text=True,
        capture_output=True,
    )
    assert completed.stdout == "0:0:600:1\n"


def _prepare_isolated_root_marker(root: Path) -> Path:
    marker = root / "var/lib/coop-vikunja-dialog/.staged-helper-failpoints-v1"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.parent.chmod(0o700)
    if not marker.exists():
        marker.write_text("staged-helper-failpoints-v1\n")
        marker.chmod(0o600)
    assert marker.is_file() and not marker.is_symlink()
    assert marker.read_text() == "staged-helper-failpoints-v1\n"
    assert stat.S_IMODE(marker.stat().st_mode) == 0o600
    assert marker.stat().st_nlink == 1
    _assert_root_evidence(root, marker)
    return marker


def _run_isolated_root(
    root: Path,
    *command: object,
    check: bool = False,
    prepare: bool = True,
    **kwargs: Any,
) -> subprocess.CompletedProcess[str]:
    if prepare:
        _prepare_isolated_root_marker(root)
    completed = subprocess.run(
        _root_contract_command(root, *command), check=check, **kwargs
    )
    if os.geteuid() != 0:
        _fakeroot_state(root).chmod(0o600)
    return completed


def _run_unprivileged_negative(
    *command: object, check: bool = False, **kwargs: Any
) -> subprocess.CompletedProcess[str]:
    assert os.geteuid() != 0, (
        "raw negative helper requires an unprivileged test account"
    )
    return subprocess.run([str(value) for value in command], check=check, **kwargs)


def test_root_contract_does_not_wrap_real_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    assert _root_contract_command(tmp_path, "id", "-u") == ["id", "-u"]


def test_root_semantic_subprocess_inventory_uses_only_central_wrappers() -> None:
    tree = ast.parse(Path(__file__).read_text())
    parents: dict[ast.AST, ast.AST] = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent

    def owner(node: ast.AST) -> str:
        current = node
        while current in parents:
            current = parents[current]
            if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef)):
                return current.name
        return "<module>"

    low_level_callers = {
        owner(node)
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "_root_contract_command"
    }
    assert low_level_callers == {
        "_assert_root_evidence",
        "_run_isolated_root",
        "test_root_contract_does_not_wrap_real_root",
    }

    root_semantic_helpers = {
        "activation-smoke",
        "arm",
        "enable-timer",
        "install-bundle",
        "quarantine",
        "register-activation-generation",
        "rollback",
        "rollback-state",
        "test-root-dialog-lifecycle",
        "verify-quarantine",
    }
    direct_bypasses: list[tuple[str, int, list[str]]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        if (
            not isinstance(node.func.value, ast.Name)
            or node.func.value.id != "subprocess"
            or node.func.attr != "run"
        ):
            continue
        values = {
            value.value
            for value in ast.walk(node)
            if isinstance(value, ast.Constant) and isinstance(value.value, str)
        }
        helpers = sorted(values & root_semantic_helpers)
        if helpers:
            direct_bypasses.append((owner(node), node.lineno, helpers))
    assert {(name, tuple(helpers)) for name, _line, helpers in direct_bypasses} == {
        (
            "test_standalone_exact_root_lifecycle_self_wraps_for_unprivileged_ci",
            ("test-root-dialog-lifecycle",),
        ),
        (
            "test_standalone_exact_root_lifecycle_rejects_invalid_marker_before_mutation",
            ("test-root-dialog-lifecycle",),
        ),
    }


def test_ci_workflow_provisions_standalone_lifecycle_test_root() -> None:
    workflow = (ROOT / ".github/workflows/ci.yml").read_text()
    provision = workflow.index(
        'dialog_install_root="$dialog_bundle_parent/install-root"'
    )
    marker = workflow.index(
        'dialog_test_marker="$dialog_install_root/var/lib/coop-vikunja-dialog/'
        '.staged-helper-failpoints-v1"'
    )
    exact_content = workflow.index(
        "printf 'staged-helper-failpoints-v1\\n' > \"$dialog_test_marker\""
    )
    metadata = workflow.index(
        'test "$(stat -c \'%u:%g:%a:%h\' "$dialog_test_marker")" = '
        '"$(id -u):$(id -g):600:1"'
    )
    state = workflow.index(
        'dialog_fakeroot_state="$dialog_bundle_parent/'
        '.install-root.isolated-root.fakeroot"'
    )
    lifecycle = workflow.index('"$dialog_bundle/test-root-dialog-lifecycle"')
    cleanup = workflow.index("cleanup_dialog_bundle()")
    cleanup_trap = workflow.index("trap cleanup_dialog_bundle EXIT")
    cleanup_device = workflow.index(
        "dialog_bundle_device=$(stat -c '%d' \"$dialog_bundle_parent\")"
    )
    cleanup_script = workflow.index('scripts/ci_dialog_cleanup.py"')
    assert cleanup < cleanup_device < cleanup_trap < provision
    assert provision < marker < exact_content < metadata < state < lifecycle
    assert cleanup_script < lifecycle
    assert "dialog_original_status=$?" in workflow
    assert "dialog_cleanup_status=0" in workflow
    assert 'exit "$dialog_original_status"' in workflow
    assert '--install-root "$dialog_install_root"' in workflow
    assert "--install-root /" not in workflow


def _dialog_cleanup_command(
    runner_temp: Path,
    target: Path,
    *,
    device: int | None = None,
    inode: int | None = None,
    uid: int | None = None,
) -> list[str]:
    metadata = target.stat()
    return [
        sys.executable,
        str(ROOT / "scripts/ci_dialog_cleanup.py"),
        "--runner-temp",
        str(runner_temp),
        "--target",
        str(target),
        "--device",
        str(metadata.st_dev if device is None else device),
        "--inode",
        str(metadata.st_ino if inode is None else inode),
        "--uid",
        str(os.geteuid() if uid is None else uid),
    ]


def test_ci_dialog_cleanup_removes_only_attested_readonly_tree(tmp_path: Path) -> None:
    runner_temp = tmp_path / "runner-temp"
    target = runner_temp / "dialog-private-bundle.fixture"
    nested = target / "install-root/opt/release"
    nested.mkdir(parents=True)
    (nested / "artifact").write_text("immutable\n")
    victim = tmp_path / "outside"
    victim.write_text("preserve\n")
    (target / "outside-link").symlink_to(victim)
    (nested / "artifact").chmod(0o444)
    for directory in (nested, nested.parent, nested.parent.parent, target):
        directory.chmod(0o555)

    completed = subprocess.run(
        _dialog_cleanup_command(runner_temp, target),
        check=False,
        text=True,
        capture_output=True,
    )

    assert completed.returncode == 0, completed.stderr
    assert not target.exists()
    assert victim.read_text() == "preserve\n"


@pytest.mark.parametrize("case", ("outside", "symlink", "device", "inode", "uid"))
def test_ci_dialog_cleanup_rejects_unattested_paths(tmp_path: Path, case: str) -> None:
    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir()
    target = runner_temp / "dialog-private-bundle.fixture"
    target.mkdir()
    command_target = target
    kwargs: dict[str, int] = {}
    if case == "outside":
        command_target = tmp_path / "dialog-private-bundle.outside"
        command_target.mkdir()
    elif case == "symlink":
        real = tmp_path / "dialog-private-bundle.real"
        real.mkdir()
        target.rmdir()
        target.symlink_to(real)
    elif case == "device":
        kwargs["device"] = target.stat().st_dev + 1
    elif case == "inode":
        kwargs["inode"] = target.stat().st_ino + 1
    else:
        kwargs["uid"] = os.geteuid() + 1

    completed = subprocess.run(
        _dialog_cleanup_command(runner_temp, command_target, **kwargs),
        check=False,
        text=True,
        capture_output=True,
    )

    assert completed.returncode != 0
    assert command_target.exists()
    assert "refusing dialog cleanup" in completed.stderr


def test_staged_activation_helpers_do_not_couple_arm_and_timer() -> None:
    combined = (BASE / "activate").read_text()
    register = (BASE / "register-activation-generation").read_text()
    smoke = (BASE / "activation-smoke").read_text()
    arm = (BASE / "arm").read_text()
    enable = (BASE / "enable-timer").read_text()
    timer = (BASE / "coop-vikunja-dialog.timer").read_text()
    assert "exit 2" in combined
    assert '"armed":False' in register and '"kill_switch":True' in register
    assert 'rm -f "$base/restore-quarantine"' not in register
    assert 'rm -f -- "$base/restore-quarantine"' not in smoke
    assert "systemctl" not in arm
    assert "enable --now coop-vikunja-dialog.timer" in enable
    assert "coop-vikunja-dialog.service" in enable
    assert "Persistent=false" in timer
    assert "OnActiveSec=2min" in timer
    assert "OnBootSec=" not in timer
    assert '"catch_up":False' in enable


def test_service_loads_every_staged_runtime_credential() -> None:
    unit = (BASE / "coop-vikunja-dialog.service").read_text()
    for name in (
        "activation.json",
        "activation-smoke-receipt.json",
        "arm-receipt.json",
        "timer-enable-receipt.json",
        "armed",
    ):
        assert f"LoadCredential={name}:" in unit


def test_install_requires_exact_sha_tree_and_rollback_requires_reinstall_only() -> None:
    install = (BASE / "install-bundle").read_text()
    rollback = (BASE / "rollback").read_text()
    assert "usage: install-bundle <root> <sha> <tree>" in install
    assert "usage: rollback <root>" in rollback
    assert "previous=" not in rollback
    assert "previous_tree=" not in rollback
    assert "remove_text_if_present source-sha sha" in rollback
    assert "remove_text_if_present source-tree sha" in rollback
    assert "remove-current" not in rollback
    assert "remove-current" not in install
    assert "rollback-tombstone" in rollback
    assert "reinstall required" in rollback


def test_rollback_stops_units_before_real_quarantine_verification() -> None:
    rollback = (BASE / "rollback").read_text()
    disable = rollback.index("disable --now coop-vikunja-dialog.timer")
    stop = rollback.index("stop coop-vikunja-dialog.service")
    quarantine = rollback.index('quarantine" set')
    verify = rollback.index('verify-quarantine"')
    invalidate = rollback.index("rollback-tombstone")
    assert disable < stop < quarantine < verify < invalidate
    assert (
        "disable --now coop-vikunja-dialog.timer >/dev/null 2>&1 || true"
        not in rollback
    )
    assert "stop coop-vikunja-dialog.service >/dev/null 2>&1 || true" not in rollback


def test_staged_helpers_expose_only_isolated_failpoints() -> None:
    expected = {
        "register-activation-generation": "register-after-db-accept",
        "activation-smoke": "smoke-after-execution",
        "arm": "arm-after-receipt",
        "enable-timer": "timer-after-receipt",
    }
    for helper, failpoint in expected.items():
        source = (BASE / helper).read_text()
        assert ".staged-helper-failpoints-v1" in source
        assert failpoint in source
        assert 'test "$root" != "/"' in source


@pytest.mark.parametrize(
    ("helper", "failpoint", "arguments"),
    (
        ("register-activation-generation", "register-after-db-accept", ("x",) * 5),
        ("activation-smoke", "smoke-after-execution", ("x",)),
        ("arm", "arm-after-receipt", ("x", "x")),
        ("enable-timer", "timer-after-receipt", ("x", "x")),
    ),
)
def test_staged_failpoints_are_rejected_for_production_root(
    helper: str, failpoint: str, arguments: tuple[str, ...]
) -> None:
    completed = _run_unprivileged_negative(
        BASE / helper,
        *arguments,
        check=False,
        text=True,
        capture_output=True,
        env={
            "PATH": "/usr/bin:/bin",
            "DIALOG_INSTALL_ROOT": "/",
            "DIALOG_STAGED_TEST_FAIL_AT": failpoint,
        },
    )
    assert completed.returncode != 0


def test_registration_publishes_only_after_database_acceptance() -> None:
    script = (BASE / "register-activation-generation").read_text()
    assert 'DIALOG_ACTIVATION_PATH="$base/activation.pending"' in script
    assert script.index('run" register-activation') < script.index(
        'mv -T -- "$base/activation.pending" "$base/activation.json"'
    )
    assert 'remove-digest "$base" activation.pending' in script
    assert 'rm -f "$base/activation.json"' not in script


def _registration_sandbox(
    tmp_path: Path, shadow_change: tuple[str, object] | None = None
):
    root = tmp_path / "root"
    base = root / "etc/coop-vikunja-dialog"
    helpers = root / "usr/local/libexec/coop-vikunja-dialog"
    state = root / "var/lib/coop-vikunja-dialog"
    base.mkdir(parents=True)
    helpers.mkdir(parents=True)
    state.mkdir(parents=True)
    (helpers / "evidence-file").write_bytes((BASE / "evidence-file").read_bytes())
    (helpers / "evidence-file").chmod(0o555)
    (helpers / "lifecycle-lock").write_bytes((BASE / "lifecycle-lock").read_bytes())
    (helpers / "lifecycle-lock").chmod(0o555)
    sha, tree = "a" * 40, "b" * 40
    ceremony = "ceremony-roundtrip-0001"
    digests = {
        key: char * 64
        for key, char in (
            ("state_digest", "c"),
            ("binding_digest", "d"),
            ("watermark_digest", "e"),
            ("credential_fingerprint", "f"),
        )
    }
    context = {
        "outcome": "ok",
        "ceremony_id": ceremony,
        "baseline_instance_key": "instance",
        "baseline_generation": 1,
        **digests,
    }
    run = helpers / "run"
    run.write_text(
        "#!/bin/sh\nif [ \"$1\" = activation-context ]; then printf '%s\\n' '"
        + json.dumps(context, sort_keys=True, separators=(",", ":"))
        + "'; else exit 0; fi\n"
    )
    for name in ("quarantine", "verify-quarantine"):
        path = helpers / name
        path.write_text("#!/bin/sh\nexit 0\n")
        path.chmod(0o755)
    run.chmod(0o755)
    (base / "source-sha").write_text(sha + "\n")
    (base / "source-tree").write_text(tree + "\n")
    (base / "source-sha").chmod(0o444)
    (base / "source-tree").chmod(0o444)
    (base / "ceremony-id").write_text(ceremony + "\n")
    (base / "ceremony-id").chmod(0o600)
    (base / "restore-quarantine").write_text("quarantined\n")
    (base / "restore-quarantine").chmod(0o600)
    receipts = {
        "migration-receipt.json": {
            "schema": 1,
            "source_sha": sha,
            "ceremony_id": ceremony,
            "outcome": "ok",
            "to_version": 9,
        },
        "baseline-receipt.json": {
            "source_sha": sha,
            "ceremony_id": ceremony,
            "state": "SEALED",
            "runs": 0,
            "drafts": 0,
            "approvals": 0,
            "outbox": 0,
            "cutoff": 0,
            "denominator": 0,
            "inventory_digest": "1" * 64,
            "binding_inventory_digest": "2" * 64,
        },
        "review-b-pass.json": {
            "source_sha": sha,
            "ceremony_id": ceremony,
            "verdict": "B-PASS",
        },
        "health-receipt.json": {
            "source_sha": sha,
            "ceremony_id": ceremony,
            "outcome": "ok",
            "command": "preflight",
            "checks": {
                "gmail": "attested",
                "calendar": "attested",
                "hermes": "attested",
            },
        },
    }
    shadow = {
        "schema": 1,
        "outcome": "shadow",
        "command": "shadow",
        "ceremony_id": ceremony,
        "source_sha": sha,
        "baseline_instance_key": "instance",
        "baseline_generation": 1,
        "mapping_digest": digests["binding_digest"],
        "watermark_digest": digests["watermark_digest"],
        "state_digest": digests["state_digest"],
        "credential_fingerprint": digests["credential_fingerprint"],
    }
    for key in (
        "comments",
        "inbounds",
        "bindings",
        "package_bindings",
        "mute",
        "transitions",
        "send_ready",
        "approvals",
        "send_uncertain",
        "submitted",
        "writes",
        "outbox",
        "provider_mutations",
        "calendar_writes",
        "vikunja_writes",
        "hermes_writes",
        "gmail_business_writes",
    ):
        shadow[key] = 0
    if shadow_change:
        key, value = shadow_change
        if value is None:
            shadow.pop(key)
        else:
            shadow[key] = value
    receipts["shadow-a.json"] = shadow
    receipts["shadow-b.json"] = dict(shadow)
    for name, value in receipts.items():
        path = base / name
        path.write_text(json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n")
        path.chmod(0o600)
    approval = {
        "schema": 1,
        "stage": "register-activation-generation",
        "platform": "discord",
        "message_id": "1312345678901234567",
        "text": "Register generation 1",
    }
    approval["text_sha256"] = hashlib.sha256(approval["text"].encode()).hexdigest()
    approval_path = base / "approval.json"
    approval_path.write_text(
        json.dumps(approval, sort_keys=True, separators=(",", ":")) + "\n"
    )
    approval_path.chmod(0o600)
    for path in (approval_path, *(base / name for name in receipts)):
        _assert_root_evidence(root, path)
    return root, sha, tree, approval_path


def test_two_canonical_fresh_shadows_register_exact_candidate(tmp_path: Path) -> None:
    root, sha, tree, approval = _registration_sandbox(tmp_path)
    raw_command = [
        str(BASE / "register-activation-generation"),
        str(root),
        sha,
        tree,
        "1",
        str(approval),
    ]
    if os.geteuid() != 0:
        unprivileged = _run_unprivileged_negative(
            *raw_command,
            check=False,
            text=True,
            capture_output=True,
        )
        assert unprivileged.returncode != 0
        assert unprivileged.stderr == "dialog lifecycle lock directory invalid\n"
        assert not (root / "etc/coop-vikunja-dialog/activation.json").exists()
    result = _run_isolated_root(
        root,
        *raw_command,
        check=False,
        text=True,
        capture_output=True,
    )
    assert result.returncode == 0, result.stderr
    activation = json.loads(
        (root / "etc/coop-vikunja-dialog/activation.json").read_text()
    )
    assert activation["source_sha"] == sha
    assert activation["source_tree"] == tree


def test_registration_fixture_approval_is_exact_and_metadata_drift_fails(
    tmp_path: Path,
) -> None:
    root, sha, tree, approval = _registration_sandbox(tmp_path)
    value = json.loads(approval.read_text())
    assert set(value) == {
        "schema",
        "stage",
        "platform",
        "message_id",
        "text",
        "text_sha256",
    }
    assert value["schema"] == 1
    assert value["stage"] == "register-activation-generation"
    assert value["platform"] == "discord"
    assert value["message_id"] == "1312345678901234567"
    assert value["text_sha256"] == hashlib.sha256(value["text"].encode()).hexdigest()
    subprocess.run(["chmod", "0644", str(approval)], check=True)
    result = _run_isolated_root(
        root,
        BASE / "register-activation-generation",
        root,
        sha,
        tree,
        "1",
        approval,
        check=False,
        text=True,
        capture_output=True,
    )
    assert result.returncode != 0
    assert result.stderr == "approval metadata invalid\n"
    assert not (root / "etc/coop-vikunja-dialog/activation.json").exists()


@pytest.mark.parametrize("change", (("provider_mutations", None), ("unexpected", 0)))
def test_registration_rejects_missing_or_extra_shadow_fields(
    tmp_path: Path, change: tuple[str, object]
) -> None:
    root, sha, tree, approval = _registration_sandbox(tmp_path, change)
    result = _run_isolated_root(
        root,
        BASE / "register-activation-generation",
        root,
        sha,
        tree,
        "1",
        approval,
        check=False,
        text=True,
        capture_output=True,
    )
    assert result.returncode != 0
    assert not (root / "etc/coop-vikunja-dialog/activation.json").exists()


def test_smoke_and_arm_are_crash_recoverable() -> None:
    smoke = (BASE / "activation-smoke").read_text()
    arm = (BASE / "arm").read_text()
    assert "activation-smoke.pending" in smoke
    assert smoke.index("activation-smoke.pending") < smoke.index(
        'run" activation-smoke'
    )
    assert 'ensure "$base" armed armed' in arm
    assert "arm-after-receipt" in arm
    assert 'remove "$base" restore-quarantine quarantine' in arm


def test_smoke_pending_without_durable_result_requires_new_generation(
    tmp_path: Path,
) -> None:
    root = tmp_path / "root"
    base = root / "etc/coop-vikunja-dialog"
    helpers = root / "usr/local/libexec/coop-vikunja-dialog"
    base.mkdir(parents=True)
    helpers.mkdir(parents=True)
    (helpers / "activation-smoke").write_bytes((BASE / "activation-smoke").read_bytes())
    (helpers / "evidence-file").write_bytes((BASE / "evidence-file").read_bytes())
    (helpers / "lifecycle-lock").write_bytes((BASE / "lifecycle-lock").read_bytes())
    (helpers / "verify-quarantine").write_text("#!/bin/sh\nexit 0\n")
    for helper in (
        helpers / "activation-smoke",
        helpers / "evidence-file",
        helpers / "lifecycle-lock",
        helpers / "verify-quarantine",
    ):
        helper.chmod(0o555)
    (base / "restore-quarantine").write_text("quarantined\n")
    (base / "restore-quarantine").chmod(0o600)
    (base / "activation-smoke.pending").write_text("pending\n")
    for artifact in (base / "restore-quarantine", base / "activation-smoke.pending"):
        artifact.chmod(0o600)
    completed = _run_isolated_root(
        root,
        helpers / "activation-smoke",
        root,
        check=False,
        text=True,
        capture_output=True,
    )
    assert completed.returncode != 0
    assert (
        completed.stderr
        == "activation smoke execution uncertain; rollback and register a new generation\n"
    )
    assert (base / "activation-smoke.pending").read_text() == "pending\n"
    assert not (base / "activation-smoke-receipt.json").exists()


@pytest.mark.parametrize(
    "case",
    (
        "dangling-symlink",
        "valid-symlink",
        "hardlink",
        "fifo",
        "directory",
        "mode",
        "owner",
        "payload",
    ),
)
def test_smoke_never_executes_with_any_invalid_receipt_entry(
    tmp_path: Path, case: str
) -> None:
    root = tmp_path / "root"
    base = root / "etc/coop-vikunja-dialog"
    helpers = root / "usr/local/libexec/coop-vikunja-dialog"
    base.mkdir(parents=True)
    helpers.mkdir(parents=True)
    for name in ("activation-smoke", "evidence-file", "lifecycle-lock"):
        target = helpers / name
        target.write_bytes((BASE / name).read_bytes())
        target.chmod(0o555)
    (helpers / "verify-quarantine").write_text("#!/bin/sh\nexit 0\n")
    (helpers / "verify-quarantine").chmod(0o555)
    count = base / "smoke-executions"
    (helpers / "run").write_text(
        '#!/bin/sh\nprintf 1 > "$DIALOG_INSTALL_ROOT/etc/coop-vikunja-dialog/smoke-executions"\nexit 99\n'
    )
    (helpers / "run").chmod(0o555)
    (base / "activation.json").write_text("{}\n")
    (base / "activation.json").chmod(0o600)
    receipt = _publish_invalid_pending(
        root,
        case,
        name="activation-smoke-receipt.json",
        valid_payload=b"{}\n",
    )

    completed = _run_isolated_root(
        root,
        helpers / "activation-smoke",
        root,
        check=False,
        text=True,
        capture_output=True,
    )

    assert completed.returncode != 0
    assert os.path.lexists(receipt)
    assert not count.exists()


@pytest.mark.parametrize(
    "case",
    (
        "dangling-symlink",
        "valid-symlink",
        "hardlink",
        "fifo",
        "directory",
        "mode",
        "owner",
        "payload",
    ),
)
def test_smoke_never_clears_any_invalid_result_entry(tmp_path: Path, case: str) -> None:
    root = tmp_path / "root"
    base = root / "etc/coop-vikunja-dialog"
    helpers = root / "usr/local/libexec/coop-vikunja-dialog"
    base.mkdir(parents=True)
    helpers.mkdir(parents=True)
    for name in ("activation-smoke", "evidence-file", "lifecycle-lock"):
        target = helpers / name
        target.write_bytes((BASE / name).read_bytes())
        target.chmod(0o555)
    (helpers / "verify-quarantine").write_text("#!/bin/sh\nexit 0\n")
    (helpers / "verify-quarantine").chmod(0o555)
    (base / "activation-smoke.pending").write_text("pending\n")
    (base / "activation-smoke.pending").chmod(0o600)
    result = _publish_invalid_pending(
        root,
        case,
        name="activation-smoke-result.pending",
        valid_payload=b"{}\n",
    )

    completed = _run_isolated_root(
        root,
        helpers / "activation-smoke",
        root,
        check=False,
        text=True,
        capture_output=True,
    )

    assert completed.returncode != 0
    assert os.path.lexists(result)
    assert (base / "activation-smoke.pending").read_bytes() == b"pending\n"


def test_two_concurrent_smoke_helpers_execute_once_and_loser_deletes_nothing(
    tmp_path: Path,
) -> None:
    root = tmp_path / "root"
    base = root / "etc/coop-vikunja-dialog"
    helpers = root / "usr/local/libexec/coop-vikunja-dialog"
    base.mkdir(parents=True)
    helpers.mkdir(parents=True)
    for name in ("activation-smoke", "evidence-file", "lifecycle-lock"):
        target = helpers / name
        target.write_bytes((BASE / name).read_bytes())
        target.chmod(0o555)
    (helpers / "verify-quarantine").write_text("#!/bin/sh\nexit 0\n")
    (helpers / "verify-quarantine").chmod(0o555)
    activation = {
        "schema": 3,
        "ceremony_id": "ceremony-concurrent-smoke-1",
        "generation": 1,
        "source_sha": "a" * 40,
        "source_tree": "b" * 40,
        "state_digest": "c" * 64,
        "binding_digest": "d" * 64,
        "credential_fingerprint": "e" * 64,
        "receipt_bundle_sha256": "f" * 64,
        "baseline_instance_key": "instance",
        "baseline_generation": 1,
        "armed": False,
        "kill_switch": True,
        "approval": {"message_id": "1312345678901234567"},
        "max_external_writes_per_generation": 20,
        "max_partner_sends_per_generation": 1,
    }
    (base / "activation.json").write_text(
        json.dumps(activation, sort_keys=True, separators=(",", ":")) + "\n"
    )
    (base / "restore-quarantine").write_text("quarantined\n")
    for path in (base / "activation.json", base / "restore-quarantine"):
        path.chmod(0o600)
    (helpers / "run").write_text(
        """#!/usr/bin/python3 -IB
import hashlib,json,os,pathlib,time
base=pathlib.Path(os.environ["DIALOG_INSTALL_ROOT"])/"etc/coop-vikunja-dialog"
count=base/"smoke-executions"; count.write_text(str(int(count.read_text())+1) if count.exists() else "1")
(base/"smoke-ready").write_text("ready")
time.sleep(1)
activation=json.loads((base/"activation.json").read_text()); raw=(base/"activation.json").read_bytes()
value={"schema":1,"outcome":"ok","command":"activation-smoke","ceremony_id":activation["ceremony_id"],"generation":activation["generation"],"source_sha":activation["source_sha"],"source_tree":activation["source_tree"],"activation_sha256":hashlib.sha256(raw).hexdigest()}
for key in ("outbox","send_ready","send_uncertain","writes","provider_mutations","calendar_writes","vikunja_writes","hermes_writes","gmail_business_writes"): value[key]=0
print(json.dumps(value,sort_keys=True,separators=(",",":")))
"""
    )
    (helpers / "run").chmod(0o555)
    command = """
set -eu
helper=$1; root=$2; base=$root/etc/coop-vikunja-dialog
"$helper" "$root" >"$root/first.out" 2>"$root/first.err" & first=$!
while [ ! -f "$base/smoke-ready" ]; do sleep 0.02; done
set +e
"$helper" "$root" >"$root/second.out" 2>"$root/second.err"
printf '%s' "$?" >"$root/second.rc"
set -e
wait "$first"
"""
    completed = _run_isolated_root(
        root,
        "/bin/sh",
        "-c",
        command,
        "sh",
        helpers / "activation-smoke",
        root,
        check=False,
        text=True,
        capture_output=True,
    )
    assert completed.returncode == 0, completed.stderr
    assert (root / "second.rc").read_text() == "75"
    assert (root / "second.err").read_text() == "dialog lifecycle busy\n"
    assert (base / "smoke-executions").read_text() == "1"
    assert (base / "activation-smoke-receipt.json").exists()
    assert not (base / "activation-smoke.pending").exists()
    assert not (base / "activation-smoke-result.pending").exists()


@pytest.mark.parametrize(
    "mode",
    (
        "read-fails-after-enable",
        "enabled-mismatch",
        "active-mismatch",
        "service-active",
        "compensation-disable-fails",
        "stale-inconsistent",
    ),
)
def test_timer_failures_compensate_or_quarantine_and_block_runtime(
    tmp_path: Path, mode: str
) -> None:
    root = tmp_path / "root"
    base = root / "etc/coop-vikunja-dialog"
    helpers = root / "usr/local/libexec/coop-vikunja-dialog"
    state = root / "systemctl-state"
    marker = root / "var/lib/coop-vikunja-dialog/.staged-helper-failpoints-v1"
    for directory in (base, helpers, state, marker.parent):
        directory.mkdir(parents=True)
    for helper in (
        "enable-timer",
        "evidence-file",
        "lifecycle-lock",
        "run",
        "quarantine",
    ):
        (helpers / helper).write_bytes((BASE / helper).read_bytes())
        (helpers / helper).chmod(0o555)
    marker.write_text("staged-helper-failpoints-v1\n")
    marker.chmod(0o600)
    text = "Approve enable-timer compensation regression"
    approval = {
        "schema": 1,
        "stage": "enable-timer",
        "platform": "discord",
        "message_id": "1312345678901234569",
        "text": text,
        "text_sha256": hashlib.sha256(text.encode()).hexdigest(),
    }
    approval_path = base / "approval.json"
    approval_path.write_text(
        json.dumps(approval, sort_keys=True, separators=(",", ":")) + "\n"
    )
    activation_value = {
        "schema": 3,
        "source_sha": "a" * 40,
        "source_tree": "b" * 40,
        "generation": 1,
        "ceremony_id": "ceremony-timer-compensate-1",
        "state_digest": "c" * 64,
        "binding_digest": "d" * 64,
        "credential_fingerprint": "e" * 64,
        "receipt_bundle_sha256": "f" * 64,
        "baseline_instance_key": "instance",
        "baseline_generation": 1,
        "armed": False,
        "kill_switch": True,
        "approval": {"message_id": "1312345678901234567"},
        "max_external_writes_per_generation": 20,
        "max_partner_sends_per_generation": 1,
    }
    activation = (
        json.dumps(activation_value, sort_keys=True, separators=(",", ":")) + "\n"
    ).encode()
    smoke_value = {
        "schema": 1,
        "outcome": "ok",
        "command": "activation-smoke",
        "ceremony_id": activation_value["ceremony_id"],
        "generation": 1,
        "source_sha": "a" * 40,
        "source_tree": "b" * 40,
        "activation_sha256": hashlib.sha256(activation).hexdigest(),
        "execution_id": f"{activation_value['ceremony_id']}:1:activation-smoke:1",
        "supervised": True,
    }
    for key in (
        "outbox",
        "send_ready",
        "send_uncertain",
        "writes",
        "provider_mutations",
        "calendar_writes",
        "vikunja_writes",
        "hermes_writes",
        "gmail_business_writes",
    ):
        smoke_value[key] = 0
    smoke = (
        json.dumps(smoke_value, sort_keys=True, separators=(",", ":")) + "\n"
    ).encode()
    arm_value = {
        "schema": 1,
        "stage": "arm",
        "source_sha": "a" * 40,
        "source_tree": "b" * 40,
        "generation": 1,
        "ceremony_id": activation_value["ceremony_id"],
        "activation_sha256": hashlib.sha256(activation).hexdigest(),
        "smoke_receipt_sha256": hashlib.sha256(smoke).hexdigest(),
        "approval": {"message_id": "1312345678901234568"},
    }
    arm = (json.dumps(arm_value, sort_keys=True, separators=(",", ":")) + "\n").encode()
    (base / "activation.json").write_bytes(activation)
    (base / "activation-smoke-receipt.json").write_bytes(smoke)
    (base / "arm-receipt.json").write_bytes(arm)
    receipt = {
        "schema": 1,
        "stage": "enable-timer",
        "source_sha": "a" * 40,
        "source_tree": "b" * 40,
        "generation": 1,
        "ceremony_id": activation_value["ceremony_id"],
        "approval": approval,
        "activation_sha256": hashlib.sha256(activation).hexdigest(),
        "arm_receipt_sha256": hashlib.sha256(arm).hexdigest(),
        "persistent": False,
        "catch_up": False,
    }
    (base / "timer-enable-receipt.json").write_text(
        json.dumps(receipt, sort_keys=True, separators=(",", ":")) + "\n"
    )
    (base / "armed").write_text("armed\n")
    for artifact in base.iterdir():
        artifact.chmod(0o600)
    (state / "enabled").write_text(
        "enabled" if mode == "stale-inconsistent" else "disabled"
    )
    (state / "active").write_text("inactive")
    (state / "service").write_text("inactive")
    (state / "mode").write_text(mode)
    fake = root / "fake-systemctl"
    fake.write_text(
        """#!/usr/bin/python3 -IB
import pathlib,sys,os
s=pathlib.Path(os.environ["DIALOG_SYSTEMCTL_STATE"]); mode=(s/"mode").read_text(); a=sys.argv[1:]
def get(n): return (s/n).read_text()
def put(n,v): (s/n).write_text(v)
if a[0]=="enable":
 put("enabled","enabled"); put("active","active"); put("did-enable","1")
 if mode in ("service-active","compensation-disable-fails"): put("service","active")
elif a[0]=="disable":
 if mode=="compensation-disable-fails" and (s/"did-enable").exists() and not (s/"disable-failed").exists():
  put("disable-failed","1"); raise SystemExit(1)
 put("enabled","disabled"); put("active","inactive")
elif a[0]=="stop":
 if a[1].endswith(".timer"): put("active","inactive")
 else: put("service","inactive")
elif a[0]=="is-enabled":
 if mode=="read-fails-after-enable" and (s/"did-enable").exists() and not (s/"read-failed").exists():
  put("read-failed","1"); raise SystemExit(1)
 if mode=="enabled-mismatch" and (s/"did-enable").exists() and not (s/"enabled-mismatched").exists():
  put("enabled-mismatched","1"); print("disabled")
 else: print(get("enabled"))
elif a[0]=="is-active":
 if a[1].endswith(".timer"):
  if mode=="active-mismatch" and (s/"did-enable").exists() and not (s/"active-mismatched").exists():
   put("active-mismatched","1"); print("inactive")
  else: print(get("active"))
 else: print(get("service"))
else: raise SystemExit(2)
"""
    )
    fake.chmod(0o555)
    environment = {
        "PATH": "/usr/bin:/bin",
        "DIALOG_SYSTEMCTL": str(fake),
        "DIALOG_SYSTEMCTL_STATE": str(state),
    }
    if os.geteuid() != 0:
        unprivileged = _run_unprivileged_negative(
            helpers / "enable-timer",
            root,
            approval_path,
            check=False,
            text=True,
            capture_output=True,
            env=environment,
        )
        assert unprivileged.returncode != 0
        assert unprivileged.stderr == "enable-timer requires root\n"
        assert not (base / "restore-quarantine").exists()
        assert (base / "armed").exists()
        assert not (state / "did-enable").exists()
    completed = _run_isolated_root(
        root,
        helpers / "enable-timer",
        root,
        approval_path,
        check=False,
        text=True,
        capture_output=True,
        env=environment,
    )
    assert completed.returncode != 0
    assert (base / "timer-enable-receipt.json").exists()
    assert (base / "restore-quarantine").read_text() == "quarantined\n"
    _assert_root_evidence(root, base / "restore-quarantine")
    assert not (base / "armed").exists()
    assert (
        'export DIALOG_QUARANTINE_PATH="$base/restore-quarantine"'
        in (helpers / "run").read_text()
    )
    runtime = _run_isolated_root(
        root,
        helpers / "run",
        "health",
        check=False,
        text=True,
        capture_output=True,
        env={"PATH": "/usr/bin:/bin", "DIALOG_INSTALL_ROOT": str(root)},
    )
    assert runtime.returncode != 0
    assert runtime.stderr == "timer enablement is not verified\n"
    enabled = (state / "enabled").read_text()
    active = (state / "active").read_text()
    service = (state / "service").read_text()
    final_state = (enabled, active, service)
    assert final_state == ("disabled", "inactive", "inactive") or (
        "compensation unverified; quarantine retained" in completed.stderr
    )


def _install_pending_evidence_helpers(root: Path) -> tuple[Path, Path]:
    base = root / "etc/coop-vikunja-dialog"
    helpers = root / "usr/local/libexec/coop-vikunja-dialog"
    base.mkdir(parents=True)
    helpers.mkdir(parents=True)
    for helper in (
        "run",
        "enable-timer",
        "quarantine",
        "evidence-file",
        "lifecycle-lock",
    ):
        (helpers / helper).write_bytes((BASE / helper).read_bytes())
        (helpers / helper).chmod(0o555)
    return base, helpers


def _publish_invalid_pending(
    root: Path,
    case: str,
    *,
    name: str = "timer-enable.pending",
    valid_payload: bytes = b"pending\n",
) -> Path:
    base = root / "etc/coop-vikunja-dialog"
    pending = base / name
    if case in {"dangling-symlink", "valid-symlink"}:
        target = root / "pending-target"
        if case == "valid-symlink":
            target.write_bytes(valid_payload)
            target.chmod(0o600)
        pending.symlink_to(target)
    elif case == "fifo":
        os.mkfifo(pending, 0o600)
    elif case == "directory":
        pending.mkdir(mode=0o600)
    else:
        pending.write_bytes(b"wrong\n" if case == "payload" else valid_payload)
        pending.chmod(0o644 if case == "mode" else 0o600)
        if case == "hardlink":
            os.link(pending, base / f"{name}.peer")
        elif case == "owner":
            _run_isolated_root(root, "chown", "1:1", pending, check=True)
    return pending


@pytest.mark.parametrize("action", ("verify-text", "verify-json"))
@pytest.mark.parametrize(
    "case", ("symlink", "hardlink", "fifo", "mode", "owner", "replacement")
)
def test_read_only_evidence_verification_is_descriptor_safe_without_lock(
    tmp_path: Path, action: str, case: str
) -> None:
    root = tmp_path / "root"
    _prepare_isolated_root_marker(root)
    base = root / "etc/coop-vikunja-dialog"
    base.mkdir(parents=True)
    target = base / ("source-sha" if action == "verify-text" else "receipt.json")
    payload = b"a" * 40 + b"\n" if action == "verify-text" else b'{"schema":1}\n'
    expected_mode = 0o444 if action == "verify-text" else 0o600
    target.write_bytes(payload)
    target.chmod(expected_mode)
    environment = {"PATH": "/usr/bin:/bin"}
    if case == "symlink":
        peer = base / "peer"
        target.rename(peer)
        target.symlink_to(peer)
    elif case == "hardlink":
        os.link(target, base / "peer")
    elif case == "fifo":
        target.unlink()
        os.mkfifo(target, expected_mode)
    elif case == "mode":
        target.chmod(0o600 if expected_mode == 0o444 else 0o644)
    elif case == "owner":
        _run_isolated_root(root, "chown", "1:1", target, check=True)
    else:
        replacement = base / "replacement"
        replacement.write_bytes(payload)
        replacement.chmod(expected_mode)
        environment["DIALOG_EVIDENCE_TEST_REPLACE_DURING_READ"] = replacement.name
    arguments = [
        action,
        base,
        target.name,
        "sha" if action == "verify-text" else "json",
    ]
    completed = _run_isolated_root(
        root,
        BASE / "evidence-file",
        *arguments,
        text=True,
        capture_output=True,
        env=environment,
    )
    assert completed.returncode != 0
    assert "evidence-file:" in completed.stderr


@pytest.mark.parametrize(
    "case",
    (
        "dangling-symlink",
        "valid-symlink",
        "hardlink",
        "fifo",
        "directory",
        "mode",
        "owner",
        "payload",
    ),
)
def test_runtime_blocks_every_pending_directory_entry(
    tmp_path: Path, case: str
) -> None:
    root = tmp_path / "root"
    _, helpers = _install_pending_evidence_helpers(root)
    pending = _publish_invalid_pending(root, case)

    completed = _run_isolated_root(
        root,
        helpers / "run",
        "health",
        check=False,
        text=True,
        capture_output=True,
        env={"PATH": "/usr/bin:/bin", "DIALOG_INSTALL_ROOT": str(root)},
    )

    assert completed.returncode != 0
    assert completed.stderr == "timer enablement is not verified\n"
    assert os.path.lexists(pending)


def _timer_pending_replay_fixture(
    tmp_path: Path,
) -> tuple[Path, Path, Path, dict[str, str]]:
    root = tmp_path / "root"
    base, helpers = _install_pending_evidence_helpers(root)
    state = root / "systemctl-state"
    state.mkdir()
    marker = root / "var/lib/coop-vikunja-dialog/.staged-helper-failpoints-v1"
    marker.parent.mkdir(parents=True)
    marker.write_text("staged-helper-failpoints-v1\n")
    marker.chmod(0o600)
    text = "Approve strict timer pending replay"
    approval = {
        "schema": 1,
        "stage": "enable-timer",
        "platform": "discord",
        "message_id": "1312345678901234569",
        "text": text,
        "text_sha256": hashlib.sha256(text.encode()).hexdigest(),
    }
    approval_path = base / "approval.json"
    approval_path.write_text(
        json.dumps(approval, sort_keys=True, separators=(",", ":")) + "\n"
    )
    activation_value = {
        "schema": 3,
        "source_sha": "a" * 40,
        "source_tree": "b" * 40,
        "generation": 1,
        "ceremony_id": "ceremony-timer-replay-1",
        "state_digest": "c" * 64,
        "binding_digest": "d" * 64,
        "credential_fingerprint": "e" * 64,
        "receipt_bundle_sha256": "f" * 64,
        "baseline_instance_key": "instance",
        "baseline_generation": 1,
        "armed": False,
        "kill_switch": True,
        "approval": {"message_id": "1312345678901234567"},
        "max_external_writes_per_generation": 20,
        "max_partner_sends_per_generation": 1,
    }
    activation = (
        json.dumps(activation_value, sort_keys=True, separators=(",", ":")) + "\n"
    ).encode()
    smoke_value = {
        "schema": 1,
        "outcome": "ok",
        "command": "activation-smoke",
        "ceremony_id": activation_value["ceremony_id"],
        "generation": 1,
        "source_sha": "a" * 40,
        "source_tree": "b" * 40,
        "activation_sha256": hashlib.sha256(activation).hexdigest(),
        "execution_id": f"{activation_value['ceremony_id']}:1:activation-smoke:1",
        "supervised": True,
    }
    for key in (
        "outbox",
        "send_ready",
        "send_uncertain",
        "writes",
        "provider_mutations",
        "calendar_writes",
        "vikunja_writes",
        "hermes_writes",
        "gmail_business_writes",
    ):
        smoke_value[key] = 0
    smoke = (
        json.dumps(smoke_value, sort_keys=True, separators=(",", ":")) + "\n"
    ).encode()
    arm_value = {
        "schema": 1,
        "stage": "arm",
        "source_sha": "a" * 40,
        "source_tree": "b" * 40,
        "generation": 1,
        "ceremony_id": activation_value["ceremony_id"],
        "activation_sha256": hashlib.sha256(activation).hexdigest(),
        "smoke_receipt_sha256": hashlib.sha256(smoke).hexdigest(),
        "approval": {"message_id": "1312345678901234568"},
    }
    arm = (json.dumps(arm_value, sort_keys=True, separators=(",", ":")) + "\n").encode()
    (base / "activation.json").write_bytes(activation)
    (base / "activation-smoke-receipt.json").write_bytes(smoke)
    (base / "arm-receipt.json").write_bytes(arm)
    receipt = {
        "schema": 1,
        "stage": "enable-timer",
        "source_sha": "a" * 40,
        "source_tree": "b" * 40,
        "generation": 1,
        "ceremony_id": activation_value["ceremony_id"],
        "approval": approval,
        "activation_sha256": hashlib.sha256(activation).hexdigest(),
        "arm_receipt_sha256": hashlib.sha256(arm).hexdigest(),
        "persistent": False,
        "catch_up": False,
    }
    (base / "timer-enable-receipt.json").write_text(
        json.dumps(receipt, sort_keys=True, separators=(",", ":")) + "\n"
    )
    (base / "armed").write_text("armed\n")
    for artifact in base.iterdir():
        artifact.chmod(0o600)
    for name, value in (
        ("enabled", "disabled"),
        ("active", "inactive"),
        ("service", "inactive"),
    ):
        (state / name).write_text(value)
    fake = root / "fake-systemctl"
    fake.write_text(
        """#!/bin/sh
set -eu
s=$DIALOG_SYSTEMCTL_STATE
case "$1:$2" in
  enable:--now) printf enabled > "$s/enabled"; printf active > "$s/active";;
  disable:--now) printf disabled > "$s/enabled"; printf inactive > "$s/active";;
  stop:coop-vikunja-dialog.timer) printf inactive > "$s/active";;
  stop:coop-vikunja-dialog.service) printf inactive > "$s/service";;
  is-enabled:*) cat "$s/enabled";;
  is-active:coop-vikunja-dialog.timer) cat "$s/active";;
  is-active:coop-vikunja-dialog.service) cat "$s/service";;
  *) exit 2;;
esac
"""
    )
    fake.chmod(0o555)
    environment = {
        "PATH": "/usr/bin:/bin",
        "DIALOG_SYSTEMCTL": str(fake),
        "DIALOG_SYSTEMCTL_STATE": str(state),
    }
    return root, helpers / "enable-timer", approval_path, environment


@pytest.mark.parametrize(
    "case",
    (
        "dangling-symlink",
        "valid-symlink",
        "hardlink",
        "fifo",
        "directory",
        "mode",
        "owner",
        "payload",
    ),
)
def test_enable_timer_never_replays_or_clears_invalid_pending(
    tmp_path: Path, case: str
) -> None:
    root, helper, approval, environment = _timer_pending_replay_fixture(tmp_path)
    pending = _publish_invalid_pending(root, case)

    completed = _run_isolated_root(
        root,
        helper,
        root,
        approval,
        check=False,
        text=True,
        capture_output=True,
        env=environment,
    )

    assert completed.returncode != 0
    assert os.path.lexists(pending)
    assert (root / "systemctl-state/enabled").read_text() == "disabled"
    assert (root / "systemctl-state/active").read_text() == "inactive"


@pytest.mark.parametrize(
    "case",
    (
        "dangling-symlink",
        "valid-symlink",
        "hardlink",
        "fifo",
        "directory",
        "mode",
        "owner",
        "payload",
    ),
)
def test_enable_timer_rejects_every_malformed_armed_entry(
    tmp_path: Path, case: str
) -> None:
    root, helper, approval, environment = _timer_pending_replay_fixture(tmp_path)
    armed = root / "etc/coop-vikunja-dialog/armed"
    armed.unlink()
    armed = _publish_invalid_pending(root, case, name="armed", valid_payload=b"armed\n")

    completed = _run_isolated_root(
        root,
        helper,
        root,
        approval,
        check=False,
        text=True,
        capture_output=True,
        env=environment,
    )

    assert completed.returncode != 0
    assert os.path.lexists(armed)
    assert (root / "systemctl-state/enabled").read_text() == "disabled"
    assert (root / "systemctl-state/active").read_text() == "inactive"


def test_registration_and_activation_reads_use_evidence_utility_only() -> None:
    helpers = (
        "register-activation-generation",
        "activation-smoke",
        "arm",
        "enable-timer",
        "migrate-state",
        "rollback-state",
        "rollback",
        "run",
    )
    raw_patterns = (".read_bytes()", ".read_text()", '< "$base/', '< "$etc/')
    findings: set[tuple[str, str]] = set()
    for name in helpers:
        source = (BASE / name).read_text()
        for line in source.splitlines():
            if any(pattern in line for pattern in raw_patterns):
                findings.add((name, line.strip()))
    assert findings == {
        (
            "rollback-state",
            "if hashlib.sha256(source.read_bytes()).hexdigest() != digest:",
        ),
    }
    for name in (
        "register-activation-generation",
        "activation-smoke",
        "arm",
        "enable-timer",
        "run",
    ):
        assert "verify-json" in (BASE / name).read_text() or name == "run"


@pytest.mark.parametrize("dependency", ("activation.json", "arm-receipt.json"))
@pytest.mark.parametrize(
    "case", ("dangling-symlink", "hardlink", "fifo", "directory", "mode", "payload")
)
def test_enable_timer_replay_rejects_malformed_json_dependencies(
    tmp_path: Path, dependency: str, case: str
) -> None:
    root, helper, approval, environment = _timer_pending_replay_fixture(tmp_path)
    base = root / "etc/coop-vikunja-dialog"
    original = base / dependency
    valid_payload = original.read_bytes()
    original.unlink()
    malformed = _publish_invalid_pending(
        root,
        case,
        name=dependency,
        valid_payload=valid_payload,
    )
    completed = _run_isolated_root(
        root,
        helper,
        root,
        approval,
        text=True,
        capture_output=True,
        env=environment,
    )
    assert completed.returncode != 0
    assert os.path.lexists(malformed)
    assert (root / "systemctl-state/enabled").read_text() == "disabled"


@pytest.mark.parametrize(
    "dependency", ("activation.json", "activation-smoke-receipt.json")
)
@pytest.mark.parametrize(
    "case", ("dangling-symlink", "hardlink", "fifo", "directory", "mode", "payload")
)
def test_arm_replay_rejects_malformed_json_dependencies(
    tmp_path: Path, dependency: str, case: str
) -> None:
    root, _, approval, _ = _timer_pending_replay_fixture(tmp_path)
    base = root / "etc/coop-vikunja-dialog"
    helpers = root / "usr/local/libexec/coop-vikunja-dialog"
    arm_helper = helpers / "arm"
    arm_helper.write_bytes((BASE / "arm").read_bytes())
    arm_helper.chmod(0o555)
    approval_value = json.loads(approval.read_text())
    approval_value["stage"] = "arm"
    approval.write_text(
        json.dumps(approval_value, sort_keys=True, separators=(",", ":")) + "\n"
    )
    receipt_path = base / "arm-receipt.json"
    receipt = json.loads(receipt_path.read_text())
    receipt["approval"] = approval_value
    receipt_path.write_text(
        json.dumps(receipt, sort_keys=True, separators=(",", ":")) + "\n"
    )
    receipt_path.chmod(0o600)
    original = base / dependency
    valid_payload = original.read_bytes()
    original.unlink()
    malformed = _publish_invalid_pending(
        root, case, name=dependency, valid_payload=valid_payload
    )
    completed = _run_isolated_root(
        root,
        arm_helper,
        root,
        approval,
        text=True,
        capture_output=True,
    )
    assert completed.returncode != 0
    assert os.path.lexists(malformed)
    assert (base / "armed").read_bytes() == b"armed\n"


def test_enable_timer_detects_pending_replacement_before_unlink(
    tmp_path: Path,
) -> None:
    root, helper, approval, environment = _timer_pending_replay_fixture(tmp_path)
    base = root / "etc/coop-vikunja-dialog"
    pending = base / "timer-enable.pending"
    pending.write_bytes(b"pending\n")
    pending.chmod(0o600)
    replacement = base / "timer-enable.pending.replacement"
    replacement.write_bytes(b"pending\n")
    replacement.chmod(0o600)
    replacement_inode = replacement.stat().st_ino
    environment["DIALOG_EVIDENCE_TEST_REPLACE_BEFORE_UNLINK"] = replacement.name

    completed = _run_isolated_root(
        root,
        helper,
        root,
        approval,
        check=False,
        text=True,
        capture_output=True,
        env=environment,
    )

    assert completed.returncode != 0
    assert pending.read_bytes() == b"pending\n"
    assert pending.stat().st_ino == replacement_inode
    assert not os.path.lexists(replacement)
    assert (root / "systemctl-state/enabled").read_text() == "disabled"
    assert (root / "systemctl-state/active").read_text() == "inactive"


@pytest.mark.parametrize(
    "window",
    (
        "DIALOG_EVIDENCE_TEST_REPLACE_AFTER_EXCHANGE",
        "DIALOG_EVIDENCE_TEST_REPLACE_BEFORE_TOMBSTONE_UNLINK",
    ),
)
def test_evidence_post_exchange_replacement_is_retained_and_fails_closed(
    tmp_path: Path, window: str
) -> None:
    root, helper, approval, environment = _timer_pending_replay_fixture(tmp_path)
    base = root / "etc/coop-vikunja-dialog"
    pending = base / "timer-enable.pending"
    pending.write_bytes(b"pending\n")
    pending.chmod(0o600)
    replacement = base / "timer-enable.pending.replacement"
    replacement.write_bytes(b"pending\n")
    replacement.chmod(0o600)
    replacement_inode = replacement.stat().st_ino
    environment[window] = replacement.name
    completed = _run_isolated_root(
        root,
        helper,
        root,
        approval,
        text=True,
        capture_output=True,
        env=environment,
    )
    assert completed.returncode != 0
    assert pending.stat().st_ino == replacement_inode
    assert pending.read_bytes() == b"pending\n"
    assert (root / "systemctl-state/enabled").read_text() == "disabled"


def test_enable_timer_rejects_noncanonical_test_root_replacement_hook(
    tmp_path: Path,
) -> None:
    root, helper, approval, environment = _timer_pending_replay_fixture(tmp_path)
    base = root / "etc/coop-vikunja-dialog"
    pending = base / "timer-enable.pending"
    pending.write_bytes(b"pending\n")
    pending.chmod(0o600)
    pending_inode = pending.stat().st_ino
    replacement = base / "timer-enable.pending.replacement"
    replacement.write_bytes(b"pending\n")
    replacement.chmod(0o600)
    (root / "alias").mkdir()
    alias = root / "alias/.."
    environment["DIALOG_EVIDENCE_TEST_REPLACE_BEFORE_UNLINK"] = replacement.name

    completed = _run_isolated_root(
        root,
        helper,
        alias,
        approval,
        check=False,
        text=True,
        capture_output=True,
        env=environment,
    )

    assert completed.returncode != 0
    assert pending.stat().st_ino == pending_inode
    assert replacement.read_bytes() == b"pending\n"
    assert (root / "systemctl-state/enabled").read_text() == "disabled"
    assert (root / "systemctl-state/active").read_text() == "inactive"


def test_quarantine_is_published_before_disarm_failure(tmp_path: Path) -> None:
    root = tmp_path / "root"
    base = root / "etc/coop-vikunja-dialog"
    helper_dir = root / "usr/local/libexec/coop-vikunja-dialog"
    marker = root / "var/lib/coop-vikunja-dialog/.staged-helper-failpoints-v1"
    for directory in (base, helper_dir, marker.parent):
        directory.mkdir(parents=True)
    helper = helper_dir / "quarantine"
    for name in ("quarantine", "evidence-file", "lifecycle-lock"):
        target = helper_dir / name
        target.write_bytes((BASE / name).read_bytes())
        target.chmod(0o555)
    marker.write_text("staged-helper-failpoints-v1\n")
    marker.chmod(0o600)
    (base / "armed").mkdir()
    completed = _run_isolated_root(
        root,
        "env",
        f"DIALOG_INSTALL_ROOT={root}",
        helper,
        "set",
        check=False,
        text=True,
        capture_output=True,
        env={"PATH": "/usr/bin:/bin"},
    )
    assert completed.returncode != 0
    quarantine = base / "restore-quarantine"
    assert quarantine.read_text() == "quarantined\n"
    _assert_root_evidence(root, quarantine)
    assert (base / "armed").is_dir()


def _isolated_mode(root: Path, path: Path) -> int:
    completed = _run_isolated_root(
        root,
        "stat",
        "-c",
        "%a",
        path,
        check=True,
        text=True,
        capture_output=True,
    )
    return int(completed.stdout.strip(), 8)


def _tree_mode_hash_snapshot(
    root: Path, *, isolated_root: bool = False
) -> tuple[tuple[str, str, int], ...]:
    result: list[tuple[str, str, int]] = []
    if not root.exists():
        return ()
    for path in sorted((root, *root.rglob("*"))):
        relative = "." if path == root else path.relative_to(root).as_posix()
        if relative == "var/lib/coop-vikunja-dialog/lifecycle.lock":
            continue
        metadata = path.lstat()
        if path.is_symlink():
            value = f"symlink:{os.readlink(path)}"
        elif path.is_dir():
            value = "directory"
        else:
            value = hashlib.sha256(path.read_bytes()).hexdigest()
        mode = (
            _isolated_mode(root, path)
            if isolated_root
            else stat.S_IMODE(metadata.st_mode)
        )
        result.append((relative, value, mode))
    return tuple(result)


@pytest.mark.parametrize(
    "fault",
    (
        "after-backup",
        "after-release",
        "after-units",
        "after-helpers-and-docs",
        "before-quarantine",
        "after-verification",
    ),
)
def test_install_bundle_faults_restore_existing_tree_and_remove_new_paths(
    tmp_path: Path, fault: str
) -> None:
    root = tmp_path / fault
    unit = root / "etc/systemd/system/coop-vikunja-dialog.service"
    secret = root / "etc/coop-vikunja-dialog/runtime.env"
    unit.parent.mkdir(parents=True)
    secret.parent.mkdir(parents=True)
    unit.write_text("old-unit\n")
    secret.write_text("old-secret\n")
    secret.chmod(0o600)
    sha = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=ROOT,
        check=True,
        text=True,
        capture_output=True,
    ).stdout.strip()
    bundle = tmp_path / f"bundle-{fault}"
    subprocess.run(
        [str(BASE / "build-root-dialog-probe-bundle"), str(bundle)],
        cwd=ROOT,
        check=True,
    )
    old_release = root / f"opt/coop-vikunja-dialog/releases/{sha}"
    old_runtime = old_release / "apps/api/app/old_runtime.py"
    old_runtime.parent.mkdir(parents=True)
    old_runtime.write_text("old-runtime\n")
    old_runtime.chmod(0o444)
    for directory in sorted(
        (old_release, *(path for path in old_release.rglob("*") if path.is_dir())),
        key=lambda path: len(path.parts),
        reverse=True,
    ):
        directory.chmod(0o555)
    _prepare_isolated_root_marker(root)
    before = _tree_mode_hash_snapshot(root, isolated_root=True)
    result = _run_isolated_root(
        root,
        bundle / "install-bundle",
        root,
        sha,
        "b" * 40,
        cwd=ROOT,
        check=False,
        text=True,
        capture_output=True,
        env={**os.environ, "DIALOG_INSTALL_FAIL_AT": fault},
    )
    assert result.returncode == 97
    assert _tree_mode_hash_snapshot(root, isolated_root=True) == before
    assert not list((root / "var/lib/coop-vikunja-dialog").glob(".install-*"))
    assert not list((root / "var/lib/coop-vikunja-dialog").glob(".install-backup-*"))


@pytest.mark.parametrize(
    "fault", ("during-copy", "during-chmod", "during-fsync", "during-publish")
)
def test_install_bundle_internal_interruptions_restore_immutable_target_without_residue(
    tmp_path: Path, fault: str
) -> None:
    sha = "a" * 40
    root = tmp_path / fault
    target = root / f"opt/coop-vikunja-dialog/releases/{sha}"
    old_file = target / "apps/api/app/old.py"
    old_file.parent.mkdir(parents=True)
    old_file.write_text("old\n")
    old_file.chmod(0o444)
    for directory in sorted(
        (target, *(path for path in target.rglob("*") if path.is_dir())),
        key=lambda path: len(path.parts),
        reverse=True,
    ):
        directory.chmod(0o555)
    _prepare_isolated_root_marker(root)
    before = _tree_mode_hash_snapshot(root, isolated_root=True)
    bundle = _build_private_root_probe_bundle(tmp_path / f"bundle-{fault}")
    result = _run_isolated_root(
        root,
        bundle / "install-bundle",
        root,
        sha,
        "b" * 40,
        check=False,
        text=True,
        capture_output=True,
        env={**os.environ, "DIALOG_INSTALL_FAIL_AT": fault},
    )
    assert result.returncode == 97, result.stderr
    assert _tree_mode_hash_snapshot(root, isolated_root=True) == before
    assert not list((root / "var/lib/coop-vikunja-dialog").glob(".install-*"))


def test_install_bundle_atomically_replaces_existing_immutable_release(
    tmp_path: Path,
) -> None:
    sha = "c" * 40
    root = tmp_path / "immutable-reinstall"
    target = root / f"opt/coop-vikunja-dialog/releases/{sha}"
    old_file = target / "apps/api/app/old.py"
    old_file.parent.mkdir(parents=True)
    old_file.write_text("old\n")
    old_file.chmod(0o444)
    for directory in sorted(
        (target, *(path for path in target.rglob("*") if path.is_dir())),
        key=lambda path: len(path.parts),
        reverse=True,
    ):
        directory.chmod(0o555)
    bundle = _build_private_root_probe_bundle(tmp_path / "bundle-immutable-reinstall")
    bundle_before = _private_bundle_snapshot(bundle)
    completed = _run_isolated_root(
        root,
        bundle / "install-bundle",
        root,
        sha,
        "b" * 40,
        check=False,
        text=True,
        capture_output=True,
    )
    assert completed.returncode == 0, completed.stderr
    assert not old_file.exists()
    assert (target / "apps/api/app/vikunja_agent_bridge/service.py").is_file()
    for path in (target, *target.rglob("*")):
        assert not path.is_symlink()
        if path.is_dir():
            assert _isolated_mode(root, path) == 0o555
        else:
            assert _isolated_mode(root, path) == 0o444
    assert _private_bundle_snapshot(bundle) == bundle_before
    assert not list((root / "opt/coop-vikunja-dialog/releases").glob(".install-*"))
    assert not list((root / "var/lib/coop-vikunja-dialog").glob(".install-*"))


@pytest.mark.parametrize(
    "collision", ("source-symlink", "target-symlink", "target-file", "parent-symlink")
)
def test_install_bundle_rejects_symlink_and_type_collisions_without_writes(
    tmp_path: Path, collision: str
) -> None:
    sha = "b" * 40
    root = tmp_path / collision
    root.mkdir()
    bundle = _build_private_root_probe_bundle(tmp_path / f"bundle-{collision}")
    if collision == "source-symlink":
        bundle.chmod(0o700)
        runtime = bundle / "runtime/apps/api/app/vikunja_agent_bridge/service.py"
        runtime.parent.chmod(0o700)
        runtime.chmod(0o644)
        runtime.unlink()
        runtime.symlink_to(bundle / "README.md")
    else:
        target = root / f"opt/coop-vikunja-dialog/releases/{sha}"
        if collision == "parent-symlink":
            outside = tmp_path / "outside-release-parent"
            outside.mkdir()
            (root / "opt").symlink_to(outside, target_is_directory=True)
        else:
            target.parent.mkdir(parents=True)
            if collision == "target-symlink":
                target.symlink_to(root / "outside")
            else:
                target.write_text("collision\n")
    _prepare_isolated_root_marker(root)
    before = _tree_mode_hash_snapshot(root, isolated_root=True)
    result = _run_isolated_root(
        root,
        bundle / "install-bundle",
        root,
        sha,
        "b" * 40,
        check=False,
        text=True,
        capture_output=True,
    )
    assert result.returncode != 0
    assert _tree_mode_hash_snapshot(root, isolated_root=True) == before
    assert not list((root / "var/lib/coop-vikunja-dialog").glob(".install-*"))


def test_rollback_state_fault_is_atomic_and_success_is_integrity_checked(
    tmp_path: Path,
) -> None:
    import hashlib
    import json
    import shutil
    import sqlite3

    root = tmp_path / "rollback"
    helper = root / "usr/local/libexec/coop-vikunja-dialog"
    etc = root / "etc/coop-vikunja-dialog"
    state = root / "var/lib/coop-vikunja-dialog"
    backups = state / "migration-backups"
    helper.mkdir(parents=True)
    etc.mkdir(parents=True)
    backups.mkdir(parents=True)
    for name in (
        "rollback-state",
        "verify-quarantine",
        "lifecycle-lock",
        "evidence-file",
    ):
        shutil.copy2(BASE / name, helper / name)
        (helper / name).chmod(0o755)
    marker = etc / "restore-quarantine"
    marker.write_text("quarantined\n")
    marker.chmod(0o600)
    current = state / "bridge.db"
    backup = backups / "bridge-20261212T120000Z.db"
    with sqlite3.connect(current) as connection:
        connection.execute("PRAGMA user_version=8")
        connection.execute("CREATE TABLE marker(value TEXT)")
        connection.execute("INSERT INTO marker VALUES ('current')")
    with sqlite3.connect(backup) as connection:
        connection.execute("PRAGMA user_version=7")
        connection.execute("CREATE TABLE marker(value TEXT)")
        connection.execute("INSERT INTO marker VALUES ('backup')")
    digest = hashlib.sha256(backup.read_bytes()).hexdigest()
    (etc / "migration-receipt.json").write_text(
        json.dumps(
            {
                "backup": backup.name,
                "backup_sha256": digest,
                "from_version": 7,
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        + "\n"
    )
    (etc / "migration-receipt.json").chmod(0o600)
    failed = _run_isolated_root(
        root,
        helper / "rollback-state",
        root,
        check=False,
        text=True,
        capture_output=True,
        env={**os.environ, "DIALOG_ROLLBACK_FAIL_AT": "before-replace"},
    )
    assert failed.returncode != 0
    with sqlite3.connect(current) as connection:
        assert connection.execute("SELECT value FROM marker").fetchone() == ("current",)
        assert connection.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    completed = _run_isolated_root(
        root,
        helper / "rollback-state",
        root,
        check=True,
        text=True,
        capture_output=True,
    )
    assert "integrity-verified" in completed.stdout
    with sqlite3.connect(current) as connection:
        assert connection.execute("SELECT value FROM marker").fetchone() == ("backup",)
        assert connection.execute("PRAGMA user_version").fetchone() == (7,)
        assert connection.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    assert current.stat().st_mode & 0o777 == 0o600


def test_rollback_state_rejects_wal_sidecar_symlink() -> None:
    script = (BASE / "rollback-state").read_text()
    assert "state sidecar symlink rejected" in script
    assert "BEGIN EXCLUSIVE" in script
    assert "wal_checkpoint(TRUNCATE)" in script


def _load_quarantine_verifier():
    loader = importlib.machinery.SourceFileLoader(
        "dialog_quarantine_verifier", str(BASE / "verify-quarantine")
    )
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def _systemctl_show(
    *,
    load: str,
    active: str,
    sub: str,
    unit_file: str,
    fragment: str,
    transient: str = "no",
) -> str:
    return "\n".join(
        [
            f"LoadState={load}",
            f"ActiveState={active}",
            f"SubState={sub}",
            f"FragmentPath={fragment}",
            f"UnitFileState={unit_file}",
            f"Transient={transient}",
            "",
        ]
    )


def test_dialog_unit_stays_dormant_and_sandboxed() -> None:
    text = UNIT.read_text()
    assert "ConditionPathExists=/etc/coop-vikunja-dialog/armed" in text
    assert "User=coop-vikunja-dialog" in text
    assert "NoNewPrivileges=yes" in text
    assert "ProtectSystem=strict" in text
    assert "CapabilityBoundingSet=" in text
    assert "LoadCredential=runtime.env:/etc/coop-vikunja-dialog/runtime.env" in text
    assert "LoadCredential=bindings.json:/etc/coop-vikunja-dialog/bindings.json" in text
    assert "LoadCredential=gmail-authorized-user.json:" in text
    assert "ExecStart=/usr/local/libexec/coop-vikunja-dialog/run poll-once" in text
    assert "Environment=DIALOG_REQUIRE_IDENTITY=1" in text
    assert "TimeoutStartSec=5min" in text
    assert "RuntimeMaxSec=5min" in text
    assert "--env " not in text
    assert "WantedBy=multi-user.target" not in text


def test_installed_run_migration_uses_attested_release_root(tmp_path: Path) -> None:
    committed_service = subprocess.run(
        ["git", "show", "HEAD:apps/api/app/vikunja_agent_bridge/service.py"],
        cwd=ROOT,
        check=True,
        text=True,
        capture_output=True,
    ).stdout
    if "SCHEMA_VERSION = 9" not in committed_service:
        pytest.skip(
            "exact-SHA runtime test activates after this release candidate is committed"
        )
    root = tmp_path / "sandbox"
    state = root / "var" / "lib" / "coop-vikunja-dialog"
    state.mkdir(parents=True)
    database = state / "bridge.db"
    with __import__("sqlite3").connect(database) as connection:
        connection.execute("CREATE TABLE preserved(value TEXT)")
        connection.execute("INSERT INTO preserved VALUES ('preserve-me')")
    sha = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=ROOT,
        check=True,
        text=True,
        capture_output=True,
    ).stdout.strip()
    tree = subprocess.run(
        ["git", "rev-parse", "HEAD^{tree}"],
        cwd=ROOT,
        check=True,
        text=True,
        capture_output=True,
    ).stdout.strip()
    bundle = _build_private_root_probe_bundle(tmp_path / "runtime-bundle")
    script = bundle / "install-bundle"
    assert script.exists()
    completed = _run_isolated_root(
        root, script, root, sha, tree, check=True, text=True, capture_output=True
    )
    assert "installed dormant" in completed.stdout
    with __import__("sqlite3").connect(database) as connection:
        assert connection.execute("SELECT value FROM preserved").fetchone() == (
            "preserve-me",
        )
    env = {
        "DIALOG_INSTALL_ROOT": str(root),
        "DIALOG_STATE_DB": str(root / "health.db"),
        "PATH": "/usr/bin:/bin",
    }
    run = ROOT / "infrastructure" / "vikunja-dialog-systemd" / "run"
    migration = _run_isolated_root(
        root, run, "migrate", check=False, text=True, capture_output=True, env=env
    )
    assert migration.returncode == 0
    assert '"command": "migrate"' in migration.stdout
    installed = root / "usr" / "local" / "libexec" / "coop-vikunja-dialog" / "run"
    assert installed.exists()
    text = INSTALL.read_text()
    assert "systemctl enable" not in text
    assert "systemctl start" not in text
    assert "install-bundle" in text
    assert "restore-quarantine" not in text or "install-bundle" in text


def test_dialog_release_and_root_manifests_are_current(tmp_path: Path) -> None:
    base = BASE
    subprocess.run([str(base / "update-release-manifest")], check=True)
    subprocess.run([str(base / "update-root-dialog-probe-manifest")], check=True)
    root_manifest = (base / "expected-root-dialog-probe.sha256").read_text()
    assert "usr/local/libexec/coop-vikunja-dialog-probe/gate" in root_manifest
    assert "usr/local/libexec/coop-vikunja-dialog-probe/install-bundle" in root_manifest
    assert "usr/local/libexec/coop-vikunja-dialog-probe/release-tree" in root_manifest
    gate = (base / "root-dialog-probe-gate").read_text()
    assert 'ARTIFACT_MODES = {"private-bundle.json": 0o444}' in gate
    assert "_artifact_modes(private_manifest)" in gate
    assert "caller_uid" in gate and "SUDO_UID" in gate
    assert "requested tuple is not allowlisted" in gate
    bundle = _build_private_root_probe_bundle(tmp_path / "manifest-matrix-bundle")
    negative = subprocess.run(
        [str(bundle / "test-negative-dialog-matrix")],
        check=True,
        text=True,
        capture_output=True,
    )
    assert "DIALOG_ROOT_NEGATIVE_MATRIX_PASS 24/24" in negative.stdout


def _build_private_root_probe_bundle(destination: Path) -> Path:
    subprocess.run(
        [str(BASE / "build-root-dialog-probe-bundle"), str(destination)],
        cwd=ROOT,
        check=True,
        text=True,
        capture_output=True,
    )
    return destination


def _private_bundle_snapshot(bundle: Path) -> tuple[tuple[str, str, int], ...]:
    snapshot: list[tuple[str, str, int]] = []
    forbidden_suffixes = (".pyc", ".pyo", ".tmp", ".log", ".coverage")
    for path in sorted((bundle, *bundle.rglob("*"))):
        relative = "." if path == bundle else path.relative_to(bundle).as_posix()
        metadata = path.lstat()
        assert not path.is_symlink(), relative
        if path.is_dir():
            assert stat.S_IMODE(metadata.st_mode) & 0o222 == 0, relative
            snapshot.append((relative, "directory", stat.S_IMODE(metadata.st_mode)))
            continue
        assert path.is_file(), relative
        lowered = relative.lower()
        assert "__pycache__" not in relative.split("/"), relative
        assert not lowered.endswith(forbidden_suffixes), relative
        assert "/.cache/" not in f"/{lowered}/", relative
        snapshot.append(
            (
                relative,
                hashlib.sha256(path.read_bytes()).hexdigest(),
                stat.S_IMODE(metadata.st_mode),
            )
        )
    return tuple(snapshot)


@pytest.mark.parametrize("race", ("manifest", "member", "bundle", "ancestor"))
def test_private_bundle_reader_rejects_manifest_member_and_directory_races(
    tmp_path: Path, race: str
) -> None:
    bundle = _build_private_root_probe_bundle(tmp_path / "race-bundle")
    marker = tmp_path / ".dialog-secure-snapshot-test-root"
    marker.write_text("dialog-secure-snapshot-test-v1\n")
    marker.chmod(0o600)
    completed = subprocess.run(
        [str(bundle / "verify-private-bundle"), str(bundle)],
        check=False,
        text=True,
        capture_output=True,
        env={
            "PATH": "/usr/bin:/bin",
            "DIALOG_SECURE_SNAPSHOT_TEST_RACE": race,
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONNOUSERSITE": "1",
        },
    )
    assert completed.returncode != 0


def _malicious_python_env(bundle: Path, poison: Path) -> dict[str, str]:
    poison.mkdir(mode=0o700)
    (poison / "sitecustomize.py").write_text(
        "from pathlib import Path\n"
        f"Path({str(bundle / 'sitecustomize-imported.log')!r}).write_text('imported')\n"
    )
    user_site = (
        poison
        / "user-base"
        / "lib"
        / f"python{sys.version_info.major}.{sys.version_info.minor}"
        / "site-packages"
    )
    user_site.mkdir(parents=True)
    (user_site / "usercustomize.py").write_text(
        "from pathlib import Path\n"
        f"Path({str(bundle / 'usercustomize-imported.log')!r}).write_text('imported')\n"
    )
    return {
        "PATH": "/usr/bin:/bin",
        "LANG": "C",
        "LC_ALL": "C",
        "PYTHONDONTWRITEBYTECODE": "0",
        "PYTHONPYCACHEPREFIX": str(bundle / "attacker-cache"),
        "PYTHONPATH": str(poison),
        "PYTHONHOME": str(poison / "fake-home"),
        "PYTHONUSERBASE": str(poison / "user-base"),
        "PYTHONNOUSERSITE": "0",
    }


def _object_id(spec: str) -> str:
    return subprocess.run(
        ["git", "rev-parse", spec],
        cwd=ROOT,
        check=True,
        text=True,
        capture_output=True,
    ).stdout.strip()


def _git_blob_id(path: Path) -> str:
    payload = path.read_bytes()
    return hashlib.sha1(
        b"blob " + str(len(payload)).encode() + b"\0" + payload,
        usedforsecurity=False,
    ).hexdigest()


def test_private_root_probe_bundle_is_complete_and_checkout_independent(
    tmp_path: Path,
) -> None:
    bundle = _build_private_root_probe_bundle(tmp_path / "private-bundle")
    manifest = json.loads((bundle / "private-bundle.json").read_text())
    artifacts = manifest["artifacts"]
    assert artifacts["README.md"]["source"] == (
        "infrastructure/vikunja-dialog-systemd/README.md"
    )
    assert artifacts["BEDIENUNG.md"]["source"] == "docs/coop-manager-bedienung.md"
    assert "runtime/apps/api/app/vikunja_agent_bridge/service.py" in artifacts
    assert all(value["uid"] == 0 and value["gid"] == 0 for value in artifacts.values())
    assert not (bundle / ".git").exists()
    assert not (bundle / "repository.bundle").exists()

    install_root = tmp_path / "install-root"
    commit = _object_id("HEAD")
    tree = _object_id("HEAD^{tree}")
    root_manifest = _object_id(
        "HEAD:infrastructure/vikunja-dialog-systemd/expected-root-dialog-probe.sha256"
    )
    release_manifest = _git_blob_id(bundle / "expected-release.sha256")
    completed = _run_isolated_root(
        install_root,
        bundle / "test-root-dialog-lifecycle",
        "--install-root",
        install_root,
        "--commit",
        commit,
        "--tree",
        tree,
        "--root-manifest",
        root_manifest,
        "--release-manifest",
        release_manifest,
        cwd=tmp_path,
        check=False,
        text=True,
        capture_output=True,
        env={
            "PATH": "/usr/bin:/bin",
            "LANG": "C",
            "LC_ALL": "C",
            "DIALOG_EXPECTED_COMMIT": commit,
            "DIALOG_EXPECTED_TREE": tree,
            "DIALOG_EXPECTED_ROOT_MANIFEST": root_manifest,
            "DIALOG_EXPECTED_RELEASE_MANIFEST": release_manifest,
        },
    )
    assert completed.returncode == 0, completed.stderr
    assert (
        "DIALOG_STAGED_LIFECYCLE_REGISTER_SMOKE_ARM_TIMER_ROLLBACK_DORMANT_PASS"
        in completed.stdout
    )
    assert (
        install_root / "usr/local/share/doc/coop-vikunja-dialog/README.md"
    ).read_bytes() == (bundle / "README.md").read_bytes()
    assert (
        install_root / "usr/local/share/doc/coop-vikunja-dialog/BEDIENUNG.md"
    ).read_bytes() == (bundle / "BEDIENUNG.md").read_bytes()


def test_private_bundle_authoritative_sequence_is_immutable_under_malicious_python_env(
    tmp_path: Path,
) -> None:
    bundle = _build_private_root_probe_bundle(tmp_path / "authoritative-bundle")
    expected = _private_bundle_snapshot(bundle)
    env = _malicious_python_env(bundle, tmp_path / "python-poison")
    commit = _object_id("HEAD")
    tree = _object_id("HEAD^{tree}")
    root_manifest = _object_id(
        "HEAD:infrastructure/vikunja-dialog-systemd/expected-root-dialog-probe.sha256"
    )
    release_manifest = _git_blob_id(bundle / "expected-release.sha256")

    commands = (
        [str(bundle / "verify-private-bundle"), str(bundle)],
        [str(bundle / "test-negative-dialog-matrix")],
        [str(bundle / "verify-private-bundle"), str(bundle)],
        [
            str(bundle / "test-root-dialog-lifecycle"),
            "--install-root",
            str(tmp_path / "authoritative-install-root"),
            "--commit",
            commit,
            "--tree",
            tree,
            "--root-manifest",
            root_manifest,
            "--release-manifest",
            release_manifest,
        ],
        [str(bundle / "verify-private-bundle"), str(bundle)],
    )
    lifecycle_env = {
        **env,
        "DIALOG_EXPECTED_COMMIT": commit,
        "DIALOG_EXPECTED_TREE": tree,
        "DIALOG_EXPECTED_ROOT_MANIFEST": root_manifest,
        "DIALOG_EXPECTED_RELEASE_MANIFEST": release_manifest,
    }
    for index, command in enumerate(commands):
        if index == 3:
            completed = _run_isolated_root(
                tmp_path / "authoritative-install-root",
                *command,
                cwd=tmp_path,
                check=False,
                text=True,
                capture_output=True,
                env=lifecycle_env,
            )
        else:
            completed = subprocess.run(
                command,
                cwd=tmp_path,
                check=False,
                text=True,
                capture_output=True,
                env=env,
            )
        assert completed.returncode == 0, (command, completed.stdout, completed.stderr)
        assert _private_bundle_snapshot(bundle) == expected

    assert not (bundle / "sitecustomize-imported.log").exists()
    assert not (bundle / "usercustomize-imported.log").exists()
    assert not (bundle / "attacker-cache").exists()


@pytest.mark.parametrize(
    ("kind", "relative"),
    (
        ("documentation", "README.md"),
        ("runtime", "runtime/apps/api/app/vikunja_agent_bridge/service.py"),
    ),
)
@pytest.mark.parametrize("mutation", ("missing", "extra", "symlink", "manipulated"))
def test_private_root_probe_bundle_rejects_artifact_drift_before_install(
    tmp_path: Path, mutation: str, kind: str, relative: str
) -> None:
    bundle = _build_private_root_probe_bundle(
        tmp_path / f"{kind}-{mutation}" / "bundle"
    )
    target = bundle / relative
    # The production bundle is read-only. Tests make only their isolated fixture
    # writable before introducing the deliberate contract violation.
    bundle.chmod(0o700)
    target.parent.chmod(0o700)
    target.chmod(0o644)
    if mutation == "missing":
        target.unlink()
    elif mutation == "extra":
        (bundle / "unexpected").write_text("unexpected\n")
    elif mutation == "symlink":
        target.unlink()
        target.symlink_to(bundle / "BEDIENUNG.md")
    else:
        target.write_text("manipulated\n")
    install_root = tmp_path / f"{kind}-{mutation}" / "install-root"
    rejected = _run_unprivileged_negative(
        bundle / "install-bundle",
        install_root,
        "a" * 40,
        check=False,
        text=True,
        capture_output=True,
        env={"PATH": "/usr/bin:/bin", "LANG": "C", "LC_ALL": "C"},
    )
    assert rejected.returncode != 0
    assert not install_root.exists()


def test_root_probe_sudoers_is_bound_to_real_ci_caller_and_one_command() -> None:
    sudoers = (BASE / "root-dialog-probe.sudoers").read_text().splitlines()
    rules = [line for line in sudoers if line and not line.startswith("#")]
    assert rules == [
        'gha-coop ALL=(root) NOPASSWD: /usr/local/libexec/coop-vikunja-dialog-probe/gate ""'
    ]
    assert "ALL" not in rules[0].split("NOPASSWD:", 1)[1]
    account = pwd.getpwnam("gha-coop")
    assert account.pw_uid == 992 and account.pw_uid != 0
    gate = (BASE / "root-dialog-probe-gate").read_text()
    parsed = ast.parse(gate)
    assignments = {
        node.targets[0].id: ast.literal_eval(node.value)
        for node in parsed.body
        if isinstance(node, ast.Assign)
        and len(node.targets) == 1
        and isinstance(node.targets[0], ast.Name)
        and node.targets[0].id in {"CALLER_NAME", "CALLER_UID"}
    }
    assert assignments == {"CALLER_NAME": "gha-coop", "CALLER_UID": 992}
    assert "account.pw_name != CALLER_NAME" in gate
    assert "caller != CALLER_UID" in gate
    assert 'caller != policy["caller_uid"]' in gate
    completed = subprocess.run(
        ["visudo", "-c", "-f", str(BASE / "root-dialog-probe.sudoers")],
        check=False,
        text=True,
        capture_output=True,
    )
    assert completed.returncode == 0, completed.stderr


def test_root_probe_binds_tree_and_both_manifests_as_named_parameters() -> None:
    tree = ast.parse((BASE / "root-dialog-probe-gate").read_text())
    request_keys = next(
        node
        for node in tree.body
        if isinstance(node, ast.Assign)
        and isinstance(node.targets[0], ast.Name)
        and node.targets[0].id == "REQUEST_KEYS"
    )
    assert ast.literal_eval(request_keys.value) == (
        "commit",
        "tree",
        "root_manifest",
        "release_manifest",
    )
    function = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "_run_exact_probe"
    )
    assert [argument.arg for argument in function.args.args] == [
        "artifacts",
        "artifact_modes",
    ]
    assert [argument.arg for argument in function.args.kwonlyargs] == [
        "commit",
        "tree",
        "root_manifest",
        "release_manifest",
    ]
    main = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "main"
    )
    calls = [
        node
        for node in ast.walk(main)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "_run_exact_probe"
    ]
    assert len(calls) == 1
    assert [ast.unparse(argument) for argument in calls[0].args] == [
        "artifacts",
        "artifact_modes",
    ]
    assert {
        keyword.arg: ast.unparse(keyword.value) for keyword in calls[0].keywords
    } == {
        "commit": "request['commit']",
        "tree": "request['tree']",
        "root_manifest": "request['root_manifest']",
        "release_manifest": "request['release_manifest']",
    }


def test_root_probe_manifest_installs_canonical_quarantine_verifier() -> None:
    root_manifest = (BASE / "expected-root-dialog-probe.sha256").read_text()
    release_manifest = (BASE / "expected-release.sha256").read_text()
    root_target = "usr/local/libexec/coop-vikunja-dialog-probe/verify-quarantine"
    release_target = "usr/local/libexec/coop-vikunja-dialog/verify-quarantine"
    assert root_target in root_manifest
    assert release_target in release_manifest
    gate = (BASE / "root-dialog-probe-gate").read_text()
    private_manifest = json.loads((BASE / "private-bundle.json").read_text())
    assert private_manifest["artifacts"]["verify-quarantine"]["mode"] == "0555"
    assert "artifact_modes" in gate
    assert 'str(bundle_dir / "verify-quarantine")' in gate
    assert '["/usr/bin/python3", "-I", "-B"' in gate
    assert '"preinstall_quarantine": "PASS"' in gate
    assert (
        'EVIDENCE = Path("/var/lib/coop-vikunja-dialog-probe/last-evidence.json")'
        in gate
    )
    assert '"negative_matrix": "24/24"' in gate
    assert '"unit_pair": unit_pair' in gate
    assert "_persist_evidence(result)" in gate
    lifecycle = (BASE / "test-root-dialog-lifecycle").read_text()
    assert lifecycle.count("verify-quarantine") >= 2
    assert 'quarantine" verify' not in lifecycle
    for script in (
        "install-bundle",
        "verify-installation",
        "migrate-state",
        "rollback",
        "rollback-state",
        "register-activation-generation",
        "activation-smoke",
        "arm",
    ):
        assert "verify-quarantine" in (BASE / script).read_text(), script


def test_operator_scripts_normalize_live_root_and_supply_state_database() -> None:
    run = (BASE / "run").read_text()
    verify = (BASE / "verify-installation").read_text()
    migrate = (BASE / "migrate-state").read_text()

    assert 'case "$prefix" in (/) prefix=;; esac' in run
    assert (
        'export DIALOG_STATE_DB="${DIALOG_STATE_DB:-$prefix/var/lib/coop-vikunja-dialog/bridge.db}"'
        in run
    )
    assert 'case "$root" in (/) root=;; esac' in verify
    assert '(cd "${root:-/}"' in verify
    assert 'case "$root" in (/) root=;; esac' in migrate


def test_standalone_exact_root_lifecycle_self_wraps_for_unprivileged_ci(
    tmp_path: Path,
) -> None:
    committed = subprocess.run(
        ["git", "show", "HEAD:infrastructure/vikunja-dialog-systemd/verify-quarantine"],
        cwd=ROOT,
        check=False,
        text=True,
        capture_output=True,
    )
    if committed.returncode != 0:
        pytest.skip(
            "positive verifier lifecycle activates after this candidate is committed"
        )
    if committed.stdout != (BASE / "verify-quarantine").read_text():
        pytest.skip("exact-SHA verifier activates after this candidate is committed")
    committed_lifecycle = subprocess.run(
        [
            "git",
            "show",
            "HEAD:infrastructure/vikunja-dialog-systemd/test-root-dialog-lifecycle",
        ],
        cwd=ROOT,
        check=True,
        text=True,
        capture_output=True,
    ).stdout
    if committed_lifecycle != (BASE / "test-root-dialog-lifecycle").read_text():
        pytest.skip("exact-SHA lifecycle activates after this candidate is committed")
    for relative in (
        "install-bundle",
        "release-tree",
        "expected-release.sha256",
        "expected-root-dialog-probe.sha256",
        "private-bundle.json",
    ):
        committed_artifact = subprocess.run(
            [
                "git",
                "show",
                f"HEAD:infrastructure/vikunja-dialog-systemd/{relative}",
            ],
            cwd=ROOT,
            check=False,
            capture_output=True,
        )
        if (
            committed_artifact.returncode != 0
            or committed_artifact.stdout != (BASE / relative).read_bytes()
        ):
            pytest.skip("exact-SHA bundle activates after this candidate is committed")
    commit = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=ROOT,
        check=True,
        text=True,
        capture_output=True,
    ).stdout.strip()
    tree = subprocess.run(
        ["git", "rev-parse", "HEAD^{tree}"],
        cwd=ROOT,
        check=True,
        text=True,
        capture_output=True,
    ).stdout.strip()
    root_manifest = subprocess.run(
        [
            "git",
            "rev-parse",
            "HEAD:infrastructure/vikunja-dialog-systemd/expected-root-dialog-probe.sha256",
        ],
        cwd=ROOT,
        check=True,
        text=True,
        capture_output=True,
    ).stdout.strip()
    release_manifest = subprocess.run(
        [
            "git",
            "rev-parse",
            "HEAD:infrastructure/vikunja-dialog-systemd/expected-release.sha256",
        ],
        cwd=ROOT,
        check=True,
        text=True,
        capture_output=True,
    ).stdout.strip()
    bundle = _build_private_root_probe_bundle(tmp_path / "positive-bundle")
    lifecycle_root = tmp_path / "root"
    marker = lifecycle_root / "var/lib/coop-vikunja-dialog/.staged-helper-failpoints-v1"
    marker.parent.mkdir(parents=True)
    marker.write_text("staged-helper-failpoints-v1\n")
    marker.chmod(0o600)
    result = subprocess.run(
        [
            str(bundle / "test-root-dialog-lifecycle"),
            "--install-root",
            str(lifecycle_root),
            "--commit",
            commit,
            "--tree",
            tree,
            "--root-manifest",
            root_manifest,
            "--release-manifest",
            release_manifest,
        ],
        check=False,
        text=True,
        capture_output=True,
        env={
            "PATH": "/usr/bin:/bin",
            "LANG": "C",
            "LC_ALL": "C",
            "DIALOG_EXPECTED_COMMIT": commit,
            "DIALOG_EXPECTED_TREE": tree,
            "DIALOG_EXPECTED_ROOT_MANIFEST": root_manifest,
            "DIALOG_EXPECTED_RELEASE_MANIFEST": release_manifest,
        },
    )
    assert result.returncode == 0, result.stderr
    assert (
        "DIALOG_STAGED_LIFECYCLE_REGISTER_SMOKE_ARM_TIMER_ROLLBACK_DORMANT_PASS"
        in result.stdout
    )
    assert not (tmp_path / "root/etc/coop-vikunja-dialog/armed").exists()


@pytest.mark.parametrize(
    "marker_case", ("missing", "wrong-content", "wrong-mode", "symlink")
)
def test_standalone_exact_root_lifecycle_rejects_invalid_marker_before_mutation(
    tmp_path: Path, marker_case: str
) -> None:
    if os.geteuid() == 0:
        pytest.skip("raw unprivileged entrypoint contract runs as gha-coop")
    bundle = _build_private_root_probe_bundle(tmp_path / "negative-bundle")
    lifecycle_root = tmp_path / "root"
    lifecycle_root.mkdir()
    marker = lifecycle_root / "var/lib/coop-vikunja-dialog/.staged-helper-failpoints-v1"
    if marker_case != "missing":
        marker.parent.mkdir(parents=True)
        if marker_case == "symlink":
            target = tmp_path / "marker-target"
            target.write_text("staged-helper-failpoints-v1\n")
            target.chmod(0o600)
            marker.symlink_to(target)
        else:
            marker.write_text(
                "wrong\n"
                if marker_case == "wrong-content"
                else "staged-helper-failpoints-v1\n"
            )
            marker.chmod(0o644 if marker_case == "wrong-mode" else 0o600)
    before = tuple(lifecycle_root.rglob("*"))
    identity = "a" * 40
    result = subprocess.run(
        [
            str(bundle / "test-root-dialog-lifecycle"),
            "--install-root",
            str(lifecycle_root),
            "--commit",
            identity,
            "--tree",
            identity,
            "--root-manifest",
            identity,
            "--release-manifest",
            identity,
        ],
        check=False,
        text=True,
        capture_output=True,
        env={
            "PATH": "/usr/bin:/bin",
            "LANG": "C",
            "LC_ALL": "C",
            "DIALOG_EXPECTED_COMMIT": identity,
            "DIALOG_EXPECTED_TREE": identity,
            "DIALOG_EXPECTED_ROOT_MANIFEST": identity,
            "DIALOG_EXPECTED_RELEASE_MANIFEST": identity,
        },
    )
    assert result.returncode == 78
    assert result.stderr == "isolated test-root marker invalid\n"
    assert tuple(lifecycle_root.rglob("*")) == before


@pytest.mark.parametrize(
    ("case", "arguments"),
    [
        ("swapped", "swapped"),
        ("missing-root", "missing-root"),
        ("missing-release", "missing-release"),
        ("manipulated-root", "manipulated-root"),
        ("manipulated-release", "manipulated-release"),
    ],
)
def test_exact_root_lifecycle_rejects_manifest_id_mismatch(
    tmp_path: Path, case: str, arguments: str
) -> None:
    def object_id(spec: str) -> str:
        return subprocess.run(
            ["git", "rev-parse", spec],
            cwd=ROOT,
            check=True,
            text=True,
            capture_output=True,
        ).stdout.strip()

    commit = object_id("HEAD")
    tree = object_id("HEAD^{tree}")
    root_manifest = object_id(
        "HEAD:infrastructure/vikunja-dialog-systemd/expected-root-dialog-probe.sha256"
    )
    release_manifest = object_id(
        "HEAD:infrastructure/vikunja-dialog-systemd/expected-release.sha256"
    )
    manifest_args = [
        "--root-manifest",
        root_manifest,
        "--release-manifest",
        release_manifest,
    ]
    if arguments == "swapped":
        manifest_args = [
            "--root-manifest",
            release_manifest,
            "--release-manifest",
            root_manifest,
        ]
    elif arguments == "missing-root":
        manifest_args = ["--release-manifest", release_manifest]
    elif arguments == "missing-release":
        manifest_args = ["--root-manifest", root_manifest]
    elif arguments == "manipulated-root":
        manifest_args[1] = "0" * 40
    elif arguments == "manipulated-release":
        manifest_args[3] = "f" * 40
    bundle = _build_private_root_probe_bundle(tmp_path / f"bundle-{case}")
    result = _run_unprivileged_negative(
        bundle / "test-root-dialog-lifecycle",
        "--install-root",
        tmp_path / case,
        "--commit",
        commit,
        "--tree",
        tree,
        *manifest_args,
        check=False,
        text=True,
        capture_output=True,
        env={
            "PATH": "/usr/bin:/bin",
            "LANG": "C",
            "LC_ALL": "C",
            "DIALOG_EXPECTED_COMMIT": commit,
            "DIALOG_EXPECTED_TREE": tree,
            "DIALOG_EXPECTED_ROOT_MANIFEST": root_manifest,
            "DIALOG_EXPECTED_RELEASE_MANIFEST": release_manifest,
        },
    )
    assert result.returncode != 0
    assert not (tmp_path / case / "etc/coop-vikunja-dialog/armed").exists()


def _install_quarantine_helpers(root: Path) -> Path:
    helpers = root / "usr/local/libexec/coop-vikunja-dialog"
    helpers.mkdir(parents=True, exist_ok=True)
    for name in ("quarantine", "evidence-file", "lifecycle-lock"):
        target = helpers / name
        target.write_bytes((BASE / name).read_bytes())
        target.chmod(0o555)
    return helpers / "quarantine"


def test_dialog_quarantine_is_persistent_and_activation_is_separate(
    tmp_path: Path,
) -> None:
    base = ROOT / "infrastructure" / "vikunja-dialog-systemd"
    root = tmp_path / "root"
    env = {"DIALOG_INSTALL_ROOT": str(root), "PATH": "/usr/bin:/bin"}
    quarantine = _install_quarantine_helpers(root)
    _run_isolated_root(root, quarantine, "set", check=True, env=env)
    _run_isolated_root(root, base / "verify-quarantine", check=True, env=env)
    assert (root / "etc/coop-vikunja-dialog/restore-quarantine").exists()
    assert not (root / "etc/coop-vikunja-dialog/armed").exists()


def test_quarantine_verifier_fails_closed_for_mode_arm_and_symlink(
    tmp_path: Path,
) -> None:
    root = tmp_path / "root"
    env = {"DIALOG_INSTALL_ROOT": str(root), "PATH": "/usr/bin:/bin"}
    marker = root / "etc/coop-vikunja-dialog/restore-quarantine"
    armed = root / "etc/coop-vikunja-dialog/armed"
    quarantine = _install_quarantine_helpers(root)
    _run_isolated_root(root, quarantine, "set", check=True, env=env)
    _run_isolated_root(root, BASE / "verify-quarantine", check=True, env=env)

    _run_isolated_root(root, "chmod", "0644", marker, check=True)
    mode = _run_isolated_root(root, BASE / "verify-quarantine", check=False, env=env)
    assert mode.returncode != 0
    _run_isolated_root(root, "chmod", "0600", marker, check=True)

    peer = root / "etc/coop-vikunja-dialog/restore-quarantine.peer"
    _run_isolated_root(root, "ln", marker, peer, check=True)
    hardlink = _run_isolated_root(
        root, BASE / "verify-quarantine", check=False, env=env
    )
    assert hardlink.returncode != 0
    peer.unlink()
    _run_isolated_root(root, BASE / "verify-quarantine", check=True, env=env)

    armed.write_text("armed\n")
    armed_failure = _run_isolated_root(
        root, BASE / "verify-quarantine", check=False, env=env
    )
    assert armed_failure.returncode != 0
    armed.unlink()

    target = root / "marker-target"
    target.write_text("quarantined\n")
    target.chmod(0o600)
    marker.unlink()
    marker.symlink_to(target)
    symlink = _run_isolated_root(root, BASE / "verify-quarantine", check=False, env=env)
    assert symlink.returncode != 0


def test_quarantine_setter_repairs_regular_metadata_without_following_symlinks(
    tmp_path: Path,
) -> None:
    root = tmp_path / "root"
    env = {"DIALOG_INSTALL_ROOT": str(root), "PATH": "/usr/bin:/bin"}
    marker = root / "etc/coop-vikunja-dialog/restore-quarantine"
    quarantine = _install_quarantine_helpers(root)
    _run_isolated_root(root, quarantine, "set", check=True, env=env)
    _run_isolated_root(root, "chmod", "0644", marker, check=True)
    _run_isolated_root(root, quarantine, "set", check=True, env=env)
    assert marker.read_bytes() == b"quarantined\n"
    assert _isolated_mode(root, marker) == 0o600

    victim = tmp_path / "victim"
    victim.write_bytes(b"do-not-touch\n")
    marker.unlink()
    marker.symlink_to(victim)
    rejected = _run_isolated_root(root, quarantine, "set", check=False, env=env)
    assert rejected.returncode != 0
    assert victim.read_bytes() == b"do-not-touch\n"


@pytest.mark.parametrize(
    ("unit", "payload"),
    [
        (
            "coop-vikunja-dialog.timer",
            _systemctl_show(
                load="not-found",
                active="inactive",
                sub="dead",
                unit_file="",
                fragment="",
            ),
        ),
        (
            "coop-vikunja-dialog.timer",
            _systemctl_show(
                load="loaded",
                active="inactive",
                sub="dead",
                unit_file="disabled",
                fragment="/etc/systemd/system/coop-vikunja-dialog.timer",
            ),
        ),
        (
            "coop-vikunja-dialog.service",
            _systemctl_show(
                load="not-found",
                active="inactive",
                sub="dead",
                unit_file="",
                fragment="",
            ),
        ),
        (
            "coop-vikunja-dialog.service",
            _systemctl_show(
                load="loaded",
                active="inactive",
                sub="dead",
                unit_file="static",
                fragment="/etc/systemd/system/coop-vikunja-dialog.service",
            ),
        ),
    ],
)
def test_quarantine_systemd_contract_accepts_only_safe_dormant_states(
    unit: str, payload: str
) -> None:
    verifier = _load_quarantine_verifier()
    verifier.validate_unit_state(unit, verifier.parse_systemctl_show(payload))


def test_quarantine_systemd_contract_accepts_only_coherent_unit_pairs() -> None:
    verifier = _load_quarantine_verifier()
    absent = {
        unit: verifier.parse_systemctl_show(
            _systemctl_show(
                load="not-found",
                active="inactive",
                sub="dead",
                unit_file="",
                fragment="",
            )
        )
        for unit in verifier.UNITS
    }
    installed = {
        "coop-vikunja-dialog.timer": verifier.parse_systemctl_show(
            _systemctl_show(
                load="loaded",
                active="inactive",
                sub="dead",
                unit_file="disabled",
                fragment="/etc/systemd/system/coop-vikunja-dialog.timer",
            )
        ),
        "coop-vikunja-dialog.service": verifier.parse_systemctl_show(
            _systemctl_show(
                load="loaded",
                active="inactive",
                sub="dead",
                unit_file="static",
                fragment="/etc/systemd/system/coop-vikunja-dialog.service",
            )
        ),
    }
    assert verifier.validate_unit_pair(absent) == "absent"
    assert verifier.validate_unit_pair(installed) == "installed_dormant"
    for mixed in (
        {**absent, "coop-vikunja-dialog.timer": installed["coop-vikunja-dialog.timer"]},
        {
            **absent,
            "coop-vikunja-dialog.service": installed["coop-vikunja-dialog.service"],
        },
    ):
        with pytest.raises(ValueError, match="systemd_unit_pair_mixed"):
            verifier.validate_unit_pair(mixed)


@pytest.mark.parametrize(
    "payload",
    [
        _systemctl_show(
            load="loaded",
            active="inactive",
            sub="dead",
            unit_file="enabled",
            fragment="/etc/systemd/system/coop-vikunja-dialog.timer",
        ),
        _systemctl_show(
            load="loaded",
            active="active",
            sub="waiting",
            unit_file="disabled",
            fragment="/etc/systemd/system/coop-vikunja-dialog.timer",
        ),
        _systemctl_show(
            load="loaded",
            active="activating",
            sub="start",
            unit_file="disabled",
            fragment="/etc/systemd/system/coop-vikunja-dialog.timer",
        ),
        _systemctl_show(
            load="loaded",
            active="failed",
            sub="failed",
            unit_file="disabled",
            fragment="/etc/systemd/system/coop-vikunja-dialog.timer",
        ),
        _systemctl_show(
            load="loaded",
            active="inactive",
            sub="dead",
            unit_file="disabled",
            fragment="/run/systemd/transient/coop-vikunja-dialog.timer",
            transient="yes",
        ),
    ],
)
def test_quarantine_systemd_contract_rejects_unsafe_timer_states(payload: str) -> None:
    verifier = _load_quarantine_verifier()
    with pytest.raises(ValueError, match="systemd_state_invalid"):
        verifier.validate_unit_state(
            "coop-vikunja-dialog.timer", verifier.parse_systemctl_show(payload)
        )


@pytest.mark.parametrize(
    "payload",
    [
        _systemctl_show(
            load="loaded",
            active="inactive",
            sub="dead",
            unit_file="disabled",
            fragment="/etc/systemd/system/coop-vikunja-dialog.service",
        ),
        _systemctl_show(
            load="loaded",
            active="active",
            sub="running",
            unit_file="static",
            fragment="/etc/systemd/system/coop-vikunja-dialog.service",
        ),
    ],
)
def test_quarantine_systemd_contract_rejects_service_states_outside_install_contract(
    payload: str,
) -> None:
    verifier = _load_quarantine_verifier()
    with pytest.raises(ValueError, match="systemd_state_invalid"):
        verifier.validate_unit_state(
            "coop-vikunja-dialog.service", verifier.parse_systemctl_show(payload)
        )


@pytest.mark.parametrize(
    "payload",
    [
        "LoadState=loaded\n",
        _systemctl_show(
            load="loaded",
            active="inactive",
            sub="dead",
            unit_file="disabled",
            fragment="/etc/systemd/system/coop-vikunja-dialog.timer",
        )
        + "Unexpected=value\n",
        _systemctl_show(
            load="loaded",
            active="inactive",
            sub="dead",
            unit_file="disabled",
            fragment="/etc/systemd/system/coop-vikunja-dialog.timer",
        )
        + "LoadState=loaded\n",
        "LoadState loaded\n",
        "LoadState=loaded\nActiveState=inactive\nSubState=dead",
    ],
)
def test_quarantine_systemd_contract_rejects_manipulated_show_output(
    payload: str,
) -> None:
    verifier = _load_quarantine_verifier()
    with pytest.raises(ValueError, match="systemctl_output_invalid"):
        verifier.parse_systemctl_show(payload)


def test_quarantine_systemd_contract_rejects_command_errors() -> None:
    verifier = _load_quarantine_verifier()

    def failed(*_args, **_kwargs):
        return subprocess.CompletedProcess([], 1, stdout="", stderr="failed")

    with pytest.raises(RuntimeError, match="systemctl_command_failed"):
        verifier.query_unit_state("coop-vikunja-dialog.timer", runner=failed)

    def timed_out(*_args, **_kwargs):
        raise subprocess.TimeoutExpired("systemctl", 5)

    with pytest.raises(RuntimeError, match="systemctl_command_failed"):
        verifier.query_unit_state("coop-vikunja-dialog.timer", runner=timed_out)
