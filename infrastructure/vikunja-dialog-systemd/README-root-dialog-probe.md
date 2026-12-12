# Unabhängige Root-Policy-Rotation: Dialog-Worker

Dieser Schritt gehört dem unabhängigen Platform-/Root-Policy-Owner, **nicht** dem Repo-Writer. Er wird erst für den finalen sauberen Commit ausgeführt.

## Gebundene Identität

Aus dem sauberen Checkout bestimmen:

```bash
commit=$(git rev-parse 'HEAD^{commit}')
tree=$(git rev-parse 'HEAD^{tree}')
manifest=$(git rev-parse 'HEAD:infrastructure/vikunja-dialog-systemd/expected-root-dialog-probe.sha256')
```

Alle drei Werte sind 40-stellige lowercase Git-Objekt-IDs. Das Manifest listet die exakten statischen Root-Probe-Dateien und Zielpfade. Zusätzlich wird aus genau diesem Commit ein Git-Bundle erzeugt; dessen SHA-256 geht in die Root-Policy ein.

## Root-owned Dateien

Unter `/usr/local/libexec/coop-vikunja-dialog-probe/` werden root:root, nicht symlinkbar und mit den im Gate festgelegten Modi installiert:

- `gate` (`root-dialog-probe-gate`), Installer, Runner, mutierender Quarantäne-Setter, eigenständiger read-only `verify-quarantine`, Installations-, Activation-, Rollback- und Migrationshelfer: `0555`;
- Lifecycle und Negativmatrix: `0555`;
- Unit, Timer, `expected-release.sha256`, `repository.bundle`: `0444`.

Die Sudoers-Datei wird als `/etc/sudoers.d/coop-vikunja-dialog-probe`, root:root `0440`, installiert und mit `visudo -cf` geprüft. Sie autorisiert ausschließlich den realen CI-Account `gha-coop` für exakt `/usr/local/libexec/coop-vikunja-dialog-probe/gate`, ohne Argument-Wildcard oder weitere sudo-Kommandos. Auf dem vorgesehenen Runner muss `getent passwd gha-coop` die nicht-root UID `992` ergeben. Das Repository-Bundle wird ausschließlich aus `<commit>` erzeugt und muss den Commit enthalten:

```bash
git bundle create repository.bundle HEAD
git bundle verify repository.bundle
git bundle list-heads repository.bundle
test "$(git rev-parse HEAD)" = "$commit"
```

## Policy

`/etc/coop-vikunja-dialog-probe/policy.json` ist root:root `0444` und hat exakt:

```json
{
  "schema": 1,
  "caller_uid": 992,
  "commit": "<40hex>",
  "tree": "<40hex>",
  "manifest": "<40hex>",
  "artifacts": {
    "gate": "<sha256>",
    "install-bundle": "<sha256>",
    "run": "<sha256>",
    "quarantine": "<sha256>",
    "verify-quarantine": "<sha256>",
    "verify-installation": "<sha256>",
    "activate": "<sha256>",
    "rollback": "<sha256>",
    "migrate-state": "<sha256>",
    "rollback-state": "<sha256>",
    "test-root-dialog-lifecycle": "<sha256>",
    "test-negative-dialog-matrix": "<sha256>",
    "coop-vikunja-dialog.service": "<sha256>",
    "coop-vikunja-dialog.timer": "<sha256>",
    "expected-release.sha256": "<sha256>",
    "repository.bundle": "<sha256>"
  }
}
```

`caller_uid` ist exakt die über die Account-Datenbank rückgelesene nicht-root UID `992` von `gha-coop`. Sudoers-Accountname, Policy-UID und `SUDO_UID` müssen gemeinsam stimmen. Keine zusätzlichen Keys, Wildcards oder Pfade sind erlaubt.

## Evidence

Das Gate liest nur drei kanonische newline-terminierte Felder von stdin, attestiert Caller, Policy, Eigentümer, Modi und SHA-256 jedes Root-Artefakts einschließlich des eigenständigen Quarantäne-Verifiers, klont das root-owned Bundle in ein privates temporäres Verzeichnis, übergibt Commit, Tree und Manifest explizit an den Lifecycle und führt `5/5` Negativmatrix sowie den Exact-SHA-Installations-/Migrations-/Rollback-/Dormant-Lifecycle aus. Der positive Lifecycle ruft `verify-quarantine` vor und nach Migration/Rollback auf und erzeugt niemals einen Armed-Marker. Erwartete Evidence enthält:

```json
{"dormant":true,"install":"PASS","lifecycle":"PASS","migration":"PASS","negative_matrix":"5/5","rollback":"PASS"}
```

Die Rotation autorisiert weder Merge, Produktionsinstallation, Baseline, Arm, Timerstart, Partner-Versand noch Discord-Cutover.